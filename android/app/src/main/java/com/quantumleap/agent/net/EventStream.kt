package com.quantumleap.agent.net

import android.content.Context
import android.util.Log
import com.quantumleap.agent.BuildConfig
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.Response
import okhttp3.WebSocket
import okhttp3.WebSocketListener
import org.json.JSONObject
import java.util.concurrent.TimeUnit

/**
 * Live events for this phone's tasks (any of them: typed, spoken, hands-free) from
 * WS /ws/events — what Zoro is doing, its questions and results. Reconnects with backoff;
 * after a reconnect the screen re-reads the current task so nothing is missed.
 */
class EventStream(private val ctx: Context, private val listener: Listener) {
    interface Listener {
        fun onEvent(ev: JSONObject)
        fun onLink(connected: Boolean, rejected: Boolean)
    }

    private val client = OkHttpClient.Builder()
        .pingInterval(30, TimeUnit.SECONDS)
        .connectTimeout(15, TimeUnit.SECONDS)
        .readTimeout(0, TimeUnit.MILLISECONDS)
        .build()
    @Volatile private var socket: WebSocket? = null
    @Volatile private var running = false
    @Volatile private var generation = 0
    @Volatile private var backoffMs = 1000L

    fun start() {
        if (running) return
        running = true
        open()
    }

    fun stop() {
        running = false
        generation++
        socket?.close(1000, "bye")
        socket = null
    }

    /** Reconnect now (e.g. right after signing in). */
    fun restart() {
        backoffMs = 1000L
        generation++
        socket?.cancel()
        if (running) open()
    }

    @Synchronized
    private fun open() {
        val token = Auth.token(ctx)
        if (token.isNullOrBlank()) { listener.onLink(false, true); return }
        val gen = ++generation
        val req = Request.Builder().url("${BuildConfig.BACKEND_WS_URL}/ws/events")
            .header("Authorization", "Bearer $token").build()
        socket = client.newWebSocket(req, object : WebSocketListener() {
            override fun onOpen(ws: WebSocket, response: Response) {
                if (gen != generation) return
                backoffMs = 1000L
                listener.onLink(true, false)
            }
            override fun onMessage(ws: WebSocket, text: String) {
                if (gen != generation) return
                runCatching { JSONObject(text) }.getOrNull()?.let { listener.onEvent(it) }
            }
            override fun onFailure(ws: WebSocket, t: Throwable, response: Response?) {
                if (gen != generation) return
                val rejected = response?.code == 401 || response?.code == 403
                Log.w(TAG, "events link failed: ${t.message} (${response?.code})")
                listener.onLink(false, rejected)
                retry(gen, if (rejected) 30_000L else nextDelay())
            }
            override fun onClosed(ws: WebSocket, code: Int, reason: String) {
                if (gen != generation) return
                listener.onLink(false, code == 1008)
                retry(gen, if (code == 1008) 30_000L else nextDelay())
            }
        })
    }

    private fun nextDelay(): Long {
        val d = backoffMs
        backoffMs = (backoffMs * 2).coerceAtMost(30_000L)
        return d
    }

    private fun retry(gen: Int, delayMs: Long) {
        if (!running) return
        Thread {
            try { Thread.sleep(delayMs) } catch (_: InterruptedException) {}
            if (running && gen == generation) open()
        }.start()
    }

    companion object { private const val TAG = "ZoroEvents" }
}
