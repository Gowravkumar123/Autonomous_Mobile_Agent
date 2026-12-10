package com.quantumleap.agent.net

import android.util.Log
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.Response
import okhttp3.WebSocket
import okhttp3.WebSocketListener
import org.json.JSONObject
import java.util.concurrent.TimeUnit

/**
 * Thin OkHttp WebSocket wrapper. Receives request frames from the brain and routes
 * them to [Handler]; sends replies back. Auto-reconnects with backoff so a flaky
 * link does not abandon a running task.
 */
class AgentWebSocketClient(
    /** The server address, read at every (re)connect: it can change at sign-in. */
    private val wsUrl: () -> String,
    private val deviceId: String,
    private val handler: Handler,
    /** Returns the device bearer token (null until the phone is paired). */
    private val tokenProvider: () -> String? = { null },
) {
    interface Handler {
        /** Reply with the current screen JSON (wrapped as {"screen": {...}}). */
        fun onObserve(): JSONObject
        /** Execute one action; return {"ok": true/false}. */
        fun onAct(action: JSONObject): JSONObject
        /** User performs a sensitive step (payment/auth). Block until returned; return {"ok": true}. */
        fun onHandoff(approval: JSONObject): JSONObject
        /** Show the approval UI. The user answers later via [sendApprovalResponse]. */
        fun onApprovalRequest(request: JSONObject)
        /** The agent asked a clarifying question; answer later via [sendAnswer]. */
        fun onAskUser(request: JSONObject)
        /** Status / summary pushes for the UI. */
        fun onStatus(message: JSONObject)
        /** Tools this phone offers the server ({"tools": [spec…]}), e.g. camera.capture. */
        fun onTools(): JSONObject = JSONObject().put("tools", org.json.JSONArray())
        /** Run one of those tools; return {"ok": true, "text": …} or {"ok": false, "error": …}. */
        fun onTool(name: String, args: JSONObject): JSONObject =
            JSONObject().put("ok", false).put("error", "unknown tool $name")
    }

    // Longer ping interval tolerates mobile-network jitter to the cloud backend (a 20s
    // pong timeout was dropping the socket on brief hiccups). If a flap does happen, the
    // backend re-delivers any pending prompt on reconnect, so nothing is lost.
    private val client = OkHttpClient.Builder()
        .pingInterval(40, TimeUnit.SECONDS)
        .connectTimeout(15, TimeUnit.SECONDS)
        .readTimeout(0, TimeUnit.MILLISECONDS)
        .retryOnConnectionFailure(true)
        .build()

    @Volatile private var socket: WebSocket? = null
    @Volatile private var closed = false
    /** True while the backend rejects us (not paired / revoked): retry slowly, not every 2s. */
    @Volatile var authRejected = false
        private set

    fun connect() {
        closed = false
        open()
    }

    // Each open() gets a new generation; callbacks from older sockets are ignored, so a
    // cancelled/replaced socket can never schedule a duplicate reconnect.
    @Volatile private var generation = 0

    /** Drop the current socket and reconnect now (e.g. right after pairing). */
    fun reconnectNow() {
        authRejected = false
        val old = socket
        if (!closed) open()
        old?.cancel()
    }

    fun disconnect() {
        closed = true
        socket?.close(1000, "bye")
        socket = null
    }

    fun send(json: JSONObject) {
        socket?.send(json.toString())
    }

    fun sendApprovalResponse(taskId: String, approved: Boolean, note: String = "") {
        send(JSONObject()
            .put("type", "approval_response")
            .put("task_id", taskId)
            .put("approved", approved)
            .put("note", note))
    }

    fun sendAnswer(taskId: String, answerText: String) {
        send(JSONObject()
            .put("type", "answer")
            .put("task_id", taskId)
            .put("facts", JSONObject().put("clarification_answer", answerText)))
    }

    @Synchronized
    private fun open() {
        val gen = ++generation
        val builder = Request.Builder().url("${wsUrl()}/ws/device/$deviceId")
        val token = tokenProvider()
        if (!token.isNullOrBlank()) builder.header("Authorization", "Bearer $token")
        socket = client.newWebSocket(builder.build(), object : WebSocketListener() {
            override fun onOpen(ws: WebSocket, response: Response) {
                if (gen != generation) return
                authRejected = false
                backoffMs = 1_000L
                connected = true
                Log.i(TAG, "connected as $deviceId")
            }

            override fun onMessage(ws: WebSocket, text: String) {
                dispatch(ws, JSONObject(text))
            }

            override fun onFailure(ws: WebSocket, t: Throwable, response: Response?) {
                if (gen != generation) return
                val code = response?.code
                if (code == 401 || code == 403) {
                    // Not paired, or the token was revoked: no point hammering every 2s.
                    authRejected = true
                    Log.w(TAG, "backend rejected this device ($code) — pair it in the app")
                    scheduleReconnect(gen, 30_000)
                } else {
                    Log.w(TAG, "ws failure: ${t.message}")
                    scheduleReconnect(gen, nextDelay())
                }
            }

            override fun onClosing(ws: WebSocket, code: Int, reason: String) {
                ws.close(1000, null)
            }

            override fun onClosed(ws: WebSocket, code: Int, reason: String) {
                if (gen != generation || closed) return
                if (code == 1008) {                       // policy violation: revoked
                    authRejected = true
                    Log.w(TAG, "backend closed the socket (revoked?) — pair again")
                    scheduleReconnect(gen, 30_000)
                } else {
                    scheduleReconnect(gen, nextDelay())
                }
            }
        })
    }

    /**
     * Device work (observe / act / handoff) runs on its OWN thread, one request at a time,
     * never on OkHttp's reader thread. Live on a POCO, a long observe of BookMyShow blocked
     * the reader thread: pings went unanswered, the server dropped the phone, and it
     * couldn't reconnect until the handler returned.
     */
    private val work = java.util.concurrent.Executors.newSingleThreadExecutor { r ->
        Thread(r, "agent-device-work").apply { isDaemon = true }
    }

    /** Tools (the camera's countdown + capture can take a minute) never hold up observe/act. */
    private val toolWork = java.util.concurrent.Executors.newSingleThreadExecutor { r ->
        Thread(r, "agent-tool-work").apply { isDaemon = true }
    }

    private fun dispatch(ws: WebSocket, msg: JSONObject) {
        val type = msg.optString("type")
        val rid = if (msg.has("rid")) msg.optInt("rid") else null
        when (type) {
            "tools" -> reply(ws, rid, try { handler.onTools() } catch (e: Exception) {
                JSONObject().put("tools", org.json.JSONArray()) })
            "tool" -> toolWork.execute {
                val payload = try {
                    handler.onTool(msg.optString("name"), msg.optJSONObject("args") ?: JSONObject())
                } catch (e: Exception) {
                    Log.e(TAG, "tool ${msg.optString("name")} failed", e)
                    JSONObject().put("ok", false).put("error", e.message ?: "tool failed")
                }
                reply(ws, rid, payload)
            }
            "observe", "act", "handoff" -> work.execute {
                try {
                    val payload = when (type) {
                        "observe" -> JSONObject().put("screen", handler.onObserve())
                        "act" -> handler.onAct(msg.optJSONObject("action") ?: JSONObject())
                        else -> handler.onHandoff(msg.optJSONObject("approval") ?: JSONObject())
                    }
                    reply(ws, rid, payload)
                } catch (e: Exception) {
                    Log.e(TAG, "dispatch error for $type", e)
                    if (rid != null) reply(ws, rid, JSONObject().put("ok", false).put("error", e.message))
                }
            }
            else -> try {
                when (type) {
                    "approval_request" -> handler.onApprovalRequest(msg)
                    "ask_user" -> handler.onAskUser(msg)
                    else -> handler.onStatus(msg)
                }
            } catch (e: Exception) {
                Log.e(TAG, "dispatch error for $type", e)
            }
        }
    }

    private fun reply(ws: WebSocket, rid: Int?, payload: JSONObject) {
        if (rid == null) return
        ws.send(JSONObject().put("rid", rid).put("payload", payload).toString())
    }

    /** Flaky mobile data: retry soon, then back off (1 s, 2 s, 4 s … 30 s) to save battery. */
    @Volatile private var backoffMs = 1_000L
    /** True while the device link to the server is up (shown in the app). */
    @Volatile var connected = false
        private set

    private fun nextDelay(): Long {
        val d = backoffMs
        backoffMs = (backoffMs * 2).coerceAtMost(30_000L)
        return d
    }

    private fun scheduleReconnect(gen: Int, delayMs: Long) {
        connected = false
        if (closed) return
        Thread {
            try { Thread.sleep(delayMs) } catch (_: InterruptedException) {}
            // Only reconnect if nothing newer (e.g. reconnectNow) has replaced this socket.
            if (!closed && gen == generation) open()
        }.start()
    }

    companion object { private const val TAG = "AgentWS" }
}
