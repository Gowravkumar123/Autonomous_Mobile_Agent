package com.quantumleap.agent.service

import android.accessibilityservice.AccessibilityService
import android.graphics.Bitmap
import android.os.Build
import android.util.Base64
import android.util.Log
import android.view.Display
import android.view.accessibility.AccessibilityEvent
import com.quantumleap.agent.BuildConfig
import com.quantumleap.agent.model.AgentAction
import com.quantumleap.agent.net.AgentWebSocketClient
import com.quantumleap.agent.net.Auth
import org.json.JSONObject
import java.io.ByteArrayOutputStream
import java.util.concurrent.CountDownLatch
import java.util.concurrent.Executors
import java.util.concurrent.TimeUnit

/**
 * The controlled execution device. Enabled explicitly by the user in Accessibility
 * settings. It connects to the paired backend and, on request, reports the screen or
 * performs a single permitted action. All sensitive-action gating happens on the
 * backend; this service pauses and hands control to the user for those.
 */
class AgentAccessibilityService : AccessibilityService(), AgentWebSocketClient.Handler {

    private val serializer = TreeSerializer()
    private lateinit var executor: ActionExecutor
    private var ws: AgentWebSocketClient? = null

    // Set when the brain hands over for payment/auth; the user releases it from the UI.
    @Volatile private var handoffLatch: CountDownLatch? = null
    // The most recent approval the user must answer (surfaced to the UI).
    @Volatile var pendingApproval: JSONObject? = null
        private set
    // The most recent clarifying question the agent asked (answered by voice or text).
    @Volatile var pendingQuestion: JSONObject? = null
        private set
    @Volatile var lastStatus: String = "Idle"
        private set

    override fun onServiceConnected() {
        super.onServiceConnected()
        instance = this
        executor = ActionExecutor(this)
        val deviceId = Auth.deviceId
        ws = AgentWebSocketClient({ Auth.wsUrl(this) }, deviceId, this,
                                  tokenProvider = { Auth.token(this) }).also { it.connect() }
        AgentForegroundService.keepAlive(this)   // keep the process alive + enable background voice
        lastStatus = if (Auth.isPaired(this)) "Connected. Waiting for a task."
                     else "Not paired — enter a pairing code in the app."
        Log.i(TAG, "service connected, device=$deviceId paired=${Auth.isPaired(this)}")
    }

    /** Reconnect the agent socket now (called right after pairing). */
    fun reconnect() {
        ws?.reconnectNow()
        lastStatus = "Paired. Connecting…"
    }

    /** True when the backend is refusing this device (unpaired / revoked). */
    val authRejected: Boolean
        get() = ws?.authRejected == true

    /** True while the device link to the server is up. */
    val linkUp: Boolean
        get() = ws?.connected == true

    override fun onDestroy() {
        ws?.disconnect()
        instance = null
        super.onDestroy()
    }

    // We don't react to raw events; the brain pulls the screen when it needs it.
    override fun onAccessibilityEvent(event: AccessibilityEvent?) {}
    override fun onInterrupt() {}

    // ------------------------------------------------------------------ //
    // Handler callbacks (called from the ws thread)
    // ------------------------------------------------------------------ //
    override fun onObserve(): JSONObject {
        val root = rootInActiveWindow
        val pkg = root?.packageName?.toString() ?: ""
        val activity = windows.firstOrNull()?.title?.toString() ?: ""
        val screen = serializer.capture(root, pkg, activity)
        captureScreenshotB64()?.let { screen.put("screenshot_b64", it) }
        return screen
    }

    private val screenshotExecutor = Executors.newSingleThreadExecutor()
    @Volatile private var lastShotMs = 0L

    /** Take a screenshot of the current screen as a downscaled JPEG (base64), for the
     *  vision model. The accessibility screenshot API is rate-limited (~1/sec), so we
     *  throttle and retry — a null here previously got mis-read as a "secure" screen. */
    private fun captureScreenshotB64(): String? {
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.R) return null
        repeat(3) {
            val since = System.currentTimeMillis() - lastShotMs
            if (since in 0 until 850) try { Thread.sleep(850 - since) } catch (_: InterruptedException) {}
            val shot = captureOnce()
            lastShotMs = System.currentTimeMillis()
            if (shot != null) return shot
        }
        return null
    }

    private fun captureOnce(): String? {
        val latch = CountDownLatch(1)
        var out: String? = null
        try {
            takeScreenshot(Display.DEFAULT_DISPLAY, screenshotExecutor,
                object : AccessibilityService.TakeScreenshotCallback {
                    override fun onSuccess(result: AccessibilityService.ScreenshotResult) {
                        try {
                            val hw = Bitmap.wrapHardwareBuffer(result.hardwareBuffer, result.colorSpace)
                            val soft = hw?.copy(Bitmap.Config.ARGB_8888, true)
                            hw?.recycle()
                            if (soft != null) {
                                // Password fields are blacked out before the picture
                                // leaves the phone (screenshot pixels = screen pixels).
                                val secrets = serializer.secretBounds.toList()
                                if (secrets.isNotEmpty()) {
                                    val c = android.graphics.Canvas(soft)
                                    val paint = android.graphics.Paint().apply {
                                        color = android.graphics.Color.BLACK }
                                    secrets.forEach { b ->
                                        c.drawRect(android.graphics.Rect(b.left - 4, b.top - 4,
                                            b.right + 4, b.bottom + 4), paint) }
                                }
                                val scaled = scaleDown(soft, 720)
                                val baos = ByteArrayOutputStream()
                                scaled.compress(Bitmap.CompressFormat.JPEG, 50, baos)
                                out = Base64.encodeToString(baos.toByteArray(), Base64.NO_WRAP)
                                if (scaled !== soft) scaled.recycle()
                                soft.recycle()
                            }
                        } catch (e: Exception) {
                            Log.w(TAG, "screenshot encode failed", e)
                        } finally {
                            result.hardwareBuffer.close()
                            latch.countDown()
                        }
                    }

                    override fun onFailure(errorCode: Int) {
                        Log.w(TAG, "takeScreenshot failed: $errorCode")
                        latch.countDown()
                    }
                })
            latch.await(3, TimeUnit.SECONDS)
        } catch (e: Exception) {
            Log.w(TAG, "takeScreenshot threw", e)
        }
        return out
    }

    private fun scaleDown(bmp: Bitmap, maxW: Int): Bitmap {
        if (bmp.width <= maxW) return bmp
        val ratio = maxW.toFloat() / bmp.width
        return Bitmap.createScaledBitmap(bmp, maxW, (bmp.height * ratio).toInt(), true)
    }

    override fun onAct(action: JSONObject): JSONObject {
        val ok = executor.execute(AgentAction.from(action), serializer.nodesByRef,
                                  serializer.fingerprints)
        if (ok) waitSettled()
        val out = JSONObject().put("ok", ok)
        if (!ok && executor.lastError.isNotEmpty()) out.put("error", executor.lastError)
        return out
    }

    /**
     * freefall's settle check: instead of a fixed 500 ms, wait until the screen stops
     * changing (two identical tree fingerprints 150 ms apart), up to 1.5 s. Quick screens
     * move on sooner; slow ones (a page loading, a sheet sliding up) aren't read mid-way.
     */
    private fun waitSettled() {
        val start = System.currentTimeMillis()
        Thread.sleep(150)
        var prev = screenSig()
        while (System.currentTimeMillis() - start < 1500) {
            Thread.sleep(150)
            val cur = screenSig()
            if (cur == prev) return
            prev = cur
        }
    }

    /** A cheap fingerprint of the visible tree (bounded walk: every node is an IPC call). */
    private fun screenSig(): Int {
        val root = rootInActiveWindow ?: return 0
        var h = root.packageName?.hashCode() ?: 0
        var seen = 0
        val stack = ArrayDeque<android.view.accessibility.AccessibilityNodeInfo>()
        stack.addLast(root)
        val r = android.graphics.Rect()
        while (stack.isNotEmpty() && seen < 300) {
            val n = stack.removeLast()
            seen++
            n.getBoundsInScreen(r)
            h = 31 * h + (n.text?.hashCode() ?: 0)
            h = 31 * h + (n.contentDescription?.hashCode() ?: 0)
            h = 31 * h + r.hashCode()
            h = 31 * h + (if (n.isChecked) 1 else 0)
            for (i in 0 until n.childCount) n.getChild(i)?.let { stack.addLast(it) }
        }
        return h
    }

    override fun onHandoff(approval: JSONObject): JSONObject {
        lastStatus = "Hand over: complete payment/authentication, then tap Resume."
        val latch = CountDownLatch(1)
        handoffLatch = latch
        // The real app surfaces a full-screen approval + "Resume" control here.
        latch.await(5, TimeUnit.MINUTES)
        handoffLatch = null
        lastStatus = "Resumed. Verifying result…"
        return JSONObject().put("ok", true)
    }

    override fun onApprovalRequest(request: JSONObject) {
        pendingApproval = request
        lastStatus = "Approval needed: ${request.optString("reason")}"
        // Ask by voice in the background — the UI is NOT brought to the front.
        val spoken = request.optString("title") + ". " + request.optString("summary")
        AgentForegroundService.requestApproval(this, spoken, request.optInt("risk_level", 0))
    }

    override fun onAskUser(request: JSONObject) {
        pendingQuestion = request
        val q = request.optJSONArray("questions")?.optString(0) ?: "I need more information."
        lastStatus = "Agent asks: $q"
        // Speak the question and listen for the answer in the background.
        AgentForegroundService.askUser(this, q)
    }

    override fun onStatus(message: JSONObject) {
        lastStatus = message.optString("message", message.toString())
    }

    override fun onTools(): JSONObject = JSONObject().put("tools",
        org.json.JSONArray().put(com.quantumleap.agent.ui.CameraCaptureActivity.SPEC)
            .put(AppSearch.SPEC).put(LOCK_SPEC).put(EmailSender.SPEC).put(CallControl.SPEC))

    override fun onTool(name: String, args: JSONObject): JSONObject = when (name) {
        // Started from this (system-bound) service, so Android lets the camera screen open
        // even while another app is in front.
        "camera.capture" -> com.quantumleap.agent.ui.CameraCaptureActivity.capture(this, args)
        "app.search" -> AppSearch.run(this, args)
        "phone.lock" -> lockPhone()
        "email.send" -> EmailSender.run(this, args)
        "phone.call" -> CallControl.run(this, args)
        else -> JSONObject().put("ok", false).put("error", "unknown tool $name")
    }

    /** "Zoro, lock my phone": Android's own lock screen (like the power button). Unlocking
     *  stays with the user's PIN/fingerprint - Zoro can't do that. */
    private fun lockPhone(): JSONObject {
        if (android.os.Build.VERSION.SDK_INT < android.os.Build.VERSION_CODES.P)
            return JSONObject().put("ok", false).put("error", "locking needs Android 9 or newer")
        return if (performGlobalAction(GLOBAL_ACTION_LOCK_SCREEN))
            JSONObject().put("ok", true).put("text", "Locked your phone.")
        else JSONObject().put("ok", false).put("error", "Android refused to lock the phone")
    }

    private val LOCK_SPEC: JSONObject
        get() = JSONObject()
            .put("name", "phone.lock")
            .put("description", "Lock this phone (its lock screen), instantly. Only when the " +
                "user asks to lock the phone. Zoro can't unlock it.")
            .put("input_schema", JSONObject().put("type", "object")
                .put("properties", JSONObject()).put("additionalProperties", false))
            .put("read_only", false)

    // ------------------------------------------------------------------ //
    // Called by the UI
    // ------------------------------------------------------------------ //
    fun answerApproval(approved: Boolean) {
        val req = pendingApproval ?: return
        ws?.sendApprovalResponse(req.optString("task_id"), approved)
        pendingApproval = null
    }

    /** Answer the agent's clarifying question (from voice or typed text). */
    fun answerClarification(text: String) {
        val req = pendingQuestion ?: return
        ws?.sendAnswer(req.optString("task_id"), text)
        pendingQuestion = null
    }

    /** User finished the payment/auth and wants the agent to continue. */
    fun resumeFromHandoff() {
        handoffLatch?.countDown()
    }

    companion object {
        private const val TAG = "AgentA11y"
        @Volatile var instance: AgentAccessibilityService? = null
            private set
    }
}
