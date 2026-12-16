package com.quantumleap.agent.ui

import android.Manifest
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.content.res.Configuration
import android.graphics.Color
import android.graphics.Typeface
import android.graphics.drawable.GradientDrawable
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.os.PowerManager
import android.provider.Settings
import android.speech.RecognitionListener
import android.speech.RecognizerIntent
import android.speech.SpeechRecognizer
import android.text.InputType
import android.view.Gravity
import android.view.View
import android.view.ViewGroup
import android.view.WindowManager
import android.view.inputmethod.EditorInfo
import android.widget.Button
import android.widget.EditText
import android.widget.FrameLayout
import android.widget.LinearLayout
import android.widget.ScrollView
import android.widget.TextView
import android.widget.Toast
import androidx.appcompat.app.AppCompatActivity
import androidx.core.app.ActivityCompat
import androidx.core.content.ContextCompat
import androidx.core.view.WindowInsetsControllerCompat
import com.quantumleap.agent.BuildConfig
import com.quantumleap.agent.net.Auth
import com.quantumleap.agent.net.EventStream
import com.quantumleap.agent.net.ZoroApi
import com.quantumleap.agent.service.AgentAccessibilityService
import com.quantumleap.agent.service.AgentForegroundService
import org.json.JSONObject
import java.util.Locale

/**
 * Zoro on the phone — same look and behaviour as the desktop app: sign in, then talk or
 * type in one conversation (Zoro answers, starts or steers tasks, changes the volume …),
 * watch each step live, and approve / answer right in the chat.
 */
class MainActivity : AppCompatActivity() {

    // ------------------------------------------------------------------ palette (= desktop)
    private var dark = false
    private val bg get() = if (dark) 0xFF141619.toInt() else 0xFFF6F6F3.toInt()
    private val panelC get() = if (dark) 0xFF1C1F23.toInt() else 0xFFFFFFFF.toInt()
    private val ink get() = if (dark) 0xFFE8EAED.toInt() else 0xFF1C1E22.toInt()
    private val muted get() = if (dark) 0xFFA0A6B0.toInt() else 0xFF646B76.toInt()
    private val line get() = if (dark) 0xFF2E3238.toInt() else 0xFFE1E3E7.toInt()
    private val accent get() = if (dark) 0xFF4FB386.toInt() else 0xFF2E7D5A.toInt()
    private val accentInk get() = if (dark) 0xFF0D1A13.toInt() else 0xFFFFFFFF.toInt()
    private val accentSoft get() = if (dark) 0xFF1C3329.toInt() else 0xFFE3F2EA.toInt()
    private val warn = 0xFFD98E04.toInt()
    private val danger = 0xFFC0392B.toInt()

    private val ui = Handler(Looper.getMainLooper())
    private lateinit var statusDot: View
    private lateinit var statusText: TextView
    private lateinit var content: FrameLayout
    private lateinit var signInView: View
    private lateinit var chatView: View
    private lateinit var settingsView: ScrollView
    private lateinit var messages: LinearLayout
    private lateinit var chatScroll: ScrollView
    private lateinit var cardArea: LinearLayout
    private lateinit var composer: View
    private lateinit var input: EditText
    private var onPc = false
    // Documents sent from the phone to the PC (requirements for a Claude Code build).
    private val attached = mutableListOf<Pair<String, String>>()     // upload id, name
    private val pickDocs = registerForActivityResult(
        androidx.activity.result.contract.ActivityResultContracts.OpenMultipleDocuments()
    ) { uris -> uris.take(10).forEach { uploadDoc(it) } }
    private lateinit var sendBtn: Button
    private lateinit var stopBtn: Button
    private lateinit var micBtn: Button
    private lateinit var setupCard: LinearLayout

    private var events: EventStream? = null
    @Volatile private var eventsUp = false
    private var taskId = ""
    private var taskState = ""
    private val shownTasks = mutableSetOf<String>()       // tasks whose request is in the chat
    private var lastResult = ""
    private var cardSig = ""
    private var listening = false
    private var screen = ""

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        dark = (resources.configuration.uiMode and Configuration.UI_MODE_NIGHT_MASK) ==
            Configuration.UI_MODE_NIGHT_YES
        window.setSoftInputMode(WindowManager.LayoutParams.SOFT_INPUT_ADJUST_RESIZE)
        window.statusBarColor = panelC
        window.navigationBarColor = bg
        WindowInsetsControllerCompat(window, window.decorView).apply {
            isAppearanceLightStatusBars = !dark
            isAppearanceLightNavigationBars = !dark
        }
        val root = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setBackgroundColor(bg)
            fitsSystemWindows = true
        }
        root.addView(header())
        content = FrameLayout(this)
        root.addView(content, LinearLayout.LayoutParams(-1, 0, 1f))
        signInView = signIn()
        chatView = chat()
        settingsView = settings()
        content.addView(signInView, FrameLayout.LayoutParams(-1, -1))
        content.addView(chatView, FrameLayout.LayoutParams(-1, -1))
        content.addView(settingsView, FrameLayout.LayoutParams(-1, -1))
        setContentView(root)

        events = EventStream(applicationContext, object : EventStream.Listener {
            override fun onEvent(ev: JSONObject) { ui.post { onServerEvent(ev) } }
            override fun onLink(connected: Boolean, rejected: Boolean) {
                eventsUp = connected
                ui.post {
                    if (rejected && Auth.isPaired(this@MainActivity)) {
                        // The server no longer accepts this phone's token (signed out elsewhere).
                        Auth.clear(this@MainActivity)
                        show("signin", note = "Signed out — please sign in again")
                    }
                    refreshStatus()
                }
            }
        })
        show(if (Auth.isPaired(this)) "chat" else "signin")
        if (Auth.isPaired(this)) events?.start()
        ui.post(tick)
    }

    override fun onDestroy() {
        ui.removeCallbacksAndMessages(null)
        events?.stop()
        super.onDestroy()
    }

    override fun onResume() {
        super.onResume()
        refreshSetup()
    }

    @Deprecated("Deprecated in Java")
    override fun onBackPressed() {
        if (screen == "settings") show("chat") else super.onBackPressed()
    }

    // ------------------------------------------------------------------ building blocks
    private fun dp(v: Int) = (v * resources.displayMetrics.density).toInt()

    private fun round(color: Int, radius: Int = 12, stroke: Int? = null) = GradientDrawable().apply {
        cornerRadius = dp(radius).toFloat()
        setColor(color)
        if (stroke != null) setStroke(dp(1), stroke)
    }

    private fun text(s: String, size: Float = 15f, color: Int = ink, bold: Boolean = false) =
        TextView(this).apply {
            text = s; textSize = size; setTextColor(color)
            if (bold) setTypeface(typeface, Typeface.BOLD)
            setLineSpacing(0f, 1.15f)
        }

    private fun button(label: String, kind: String = "ghost", onClick: () -> Unit) =
        Button(this).apply {
            text = label
            isAllCaps = false
            textSize = 14f
            stateListAnimator = null
            minHeight = dp(40); minimumHeight = dp(40)
            setPadding(dp(14), 0, dp(14), 0)
            when (kind) {
                "primary" -> { background = round(accent, 10); setTextColor(accentInk)
                               setTypeface(typeface, Typeface.BOLD) }
                "danger" -> { background = round(danger, 10); setTextColor(Color.WHITE)
                              setTypeface(typeface, Typeface.BOLD) }
                else -> { background = round(panelC, 10, line); setTextColor(ink) }
            }
            setOnClickListener { onClick() }
        }

    private fun field(hint: String, password: Boolean = false) = EditText(this).apply {
        this.hint = hint
        setHintTextColor(muted); setTextColor(ink); textSize = 15f
        background = round(panelC, 10, line)
        setPadding(dp(12), dp(10), dp(12), dp(10))
        inputType = if (password) InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_PASSWORD
                    else InputType.TYPE_CLASS_TEXT
        isSingleLine = true
    }

    private fun lp(w: Int = -1, h: Int = -2, top: Int = 0, bottom: Int = 0) =
        LinearLayout.LayoutParams(w, h).apply { topMargin = dp(top); bottomMargin = dp(bottom) }

    // ------------------------------------------------------------------ header
    private fun header(): View {
        val bar = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            setPadding(dp(16), dp(10), dp(10), dp(10))
            background = GradientDrawable().apply { setColor(panelC) }
        }
        bar.addView(text("Z", 16f, accentInk, bold = true).apply {
            gravity = Gravity.CENTER; background = round(accent, 16)
        }, LinearLayout.LayoutParams(dp(32), dp(32)).apply { rightMargin = dp(10) })
        bar.addView(text("Zoro", 20f, ink, bold = true))
        val pill = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            setPadding(dp(10), dp(4), dp(10), dp(4))
            background = round(bg, 20)
        }
        statusDot = View(this).apply { background = round(muted, 5) }
        pill.addView(statusDot, LinearLayout.LayoutParams(dp(8), dp(8)))
        statusText = text("Starting…", 12f, muted).apply { setPadding(dp(6), 0, 0, 0) }
        pill.addView(statusText)
        bar.addView(pill, LinearLayout.LayoutParams(-2, -2).apply { leftMargin = dp(10) })
        bar.addView(View(this), LinearLayout.LayoutParams(0, 1, 1f))
        bar.addView(pill("🎧  Talk") {
            if (!hasMic()) { askMic(); return@pill }
            AgentForegroundService.converse(this)
            toast("Hands-free: just talk. Tap Talk again to end.")
        })
        bar.addView(text("⚙", 20f, ink).apply {
            gravity = Gravity.CENTER; background = round(panelC, 18, line)
            setOnClickListener { show(if (screen == "settings") "chat" else "settings") }
        }, LinearLayout.LayoutParams(dp(38), dp(38)).apply { leftMargin = dp(8) })
        val wrap = LinearLayout(this).apply { orientation = LinearLayout.VERTICAL }
        wrap.addView(bar)
        wrap.addView(View(this).apply { setBackgroundColor(line) }, LinearLayout.LayoutParams(-1, dp(1)))
        return wrap
    }

    private fun refreshStatus() {
        val svc = AgentAccessibilityService.instance
        val (color, label) = when {
            !Auth.isPaired(this) -> muted to "Signed out"
            !eventsUp -> warn to "Connecting…"
            svc == null -> warn to "Phone control off"
            !svc.linkUp -> warn to "Reconnecting…"
            taskId.isNotEmpty() && running() -> accent to "Working"
            else -> accent to "Connected"
        }
        statusDot.background = round(color, 5)
        statusText.text = label
    }

    private val tick = object : Runnable {
        override fun run() {
            refreshStatus()
            renderCards()
            ui.postDelayed(this, 1000)
        }
    }

    // ------------------------------------------------------------------ screens
    private fun show(which: String, note: String = "") {
        screen = which
        signInView.visibility = if (which == "signin") View.VISIBLE else View.GONE
        chatView.visibility = if (which == "chat") View.VISIBLE else View.GONE
        settingsView.visibility = if (which == "settings") View.VISIBLE else View.GONE
        if (which == "signin") signInNote.text = note
        if (which == "settings") fillSettings()
        if (which == "chat") refreshSetup()
        refreshStatus()
    }

    // ---- sign in ----
    private lateinit var signInNote: TextView

    private fun signIn(): View {
        val scroll = ScrollView(this).apply { isFillViewport = true }
        val outer = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL; gravity = Gravity.CENTER
            setPadding(dp(20), dp(20), dp(20), dp(20))
        }
        val card = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(dp(20), dp(22), dp(20), dp(20))
            background = round(panelC, 16, line)
        }
        card.addView(text("Sign in to Zoro", 22f, ink, bold = true))
        card.addView(text("Sign in to your own Zoro server.", 13f, muted), lp(top = 4, bottom = 16))
        val server = field("Server, e.g. zoro.your-tailnet.ts.net").apply {
            setText(Auth.httpUrl(this@MainActivity))
            inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_URI
        }
        card.addView(text("Server", 12f, muted))
        card.addView(server, lp(top = 2, bottom = 10))
        val user = field("Username").apply { setText(Auth.user(this@MainActivity)) }
        val pass = field("Password", password = true).apply { imeOptions = EditorInfo.IME_ACTION_DONE }
        val code = field("6-digit pairing code").apply {
            inputType = InputType.TYPE_CLASS_NUMBER; visibility = View.GONE }
        signInNote = text("", 13f, danger)
        card.addView(user, lp(bottom = 10)); card.addView(pass, lp(bottom = 10)); card.addView(code, lp(bottom = 10))
        card.addView(signInNote, lp(bottom = 8))
        var useCode = false
        lateinit var go: Button
        val submit = {
            signInNote.setTextColor(danger)
            val srv = Auth.normalizeServer(server.text.toString())
            if (srv.isNotEmpty()) {
                Auth.saveServer(this, srv)
                server.setText(Auth.httpUrl(this))
            }
            if (useCode) {
                val c = code.text.toString().trim()
                if (c.length != 6) signInNote.text = "Enter the 6-digit code"
                else { go.isEnabled = false; signInNote.setTextColor(muted); signInNote.text = "Pairing…"
                    Auth.pair(this, c) { ok, msg -> ui.post { go.isEnabled = true; afterSignIn(ok, msg); if (ok) code.setText("") } } }
            } else {
                val u = user.text.toString().trim(); val p = pass.text.toString()
                if (u.isEmpty() || p.isEmpty()) signInNote.text = "Enter your username and password"
                else { go.isEnabled = false; signInNote.setTextColor(muted); signInNote.text = "Signing in…"
                    pass.setText("")                                  // never kept on screen
                    ZoroApi.login(this, u, p) { ok, msg -> ui.post { go.isEnabled = true; afterSignIn(ok, msg) } } }
            }
        }
        go = button("Sign in", "primary") { submit() }
        card.addView(go, lp(top = 4))
        pass.setOnEditorActionListener { _, id, _ -> if (id == EditorInfo.IME_ACTION_DONE) { submit(); true } else false }
        val toggle = text("Use a pairing code instead", 13f, accent).apply {
            gravity = Gravity.CENTER; setPadding(0, dp(14), 0, 0)
        }
        toggle.setOnClickListener {
            useCode = !useCode
            user.visibility = if (useCode) View.GONE else View.VISIBLE
            pass.visibility = if (useCode) View.GONE else View.VISIBLE
            code.visibility = if (useCode) View.VISIBLE else View.GONE
            go.text = if (useCode) "Pair" else "Sign in"
            toggle.text = if (useCode) "Sign in with username and password" else "Use a pairing code instead"
            signInNote.text = ""
        }
        card.addView(toggle)
        outer.addView(card, LinearLayout.LayoutParams(-1, -2))
        scroll.addView(outer)
        return scroll
    }

    private fun afterSignIn(ok: Boolean, msg: String) {
        if (!ok) { signInNote.setTextColor(danger); signInNote.text = msg; return }
        AgentAccessibilityService.instance?.reconnect()
        events?.start(); events?.restart()
        show("chat")
        toast("Signed in")
    }

    // ---- chat ----
    private fun chat(): View {
        val col = LinearLayout(this).apply { orientation = LinearLayout.VERTICAL }
        chatScroll = ScrollView(this).apply { isFillViewport = true }
        messages = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(dp(14), dp(12), dp(14), dp(12))
        }
        setupCard = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(dp(16), dp(14), dp(16), dp(14))
            background = round(panelC, 14, line)
        }
        messages.addView(setupCard, lp(bottom = 12))
        messages.addView(welcome(), lp(top = 8, bottom = 10))
        chatScroll.addView(messages)
        col.addView(chatScroll, LinearLayout.LayoutParams(-1, 0, 1f))
        cardArea = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL; setPadding(dp(12), 0, dp(12), 0)
        }
        col.addView(cardArea)
        composer = composerBar()
        col.addView(composer)
        return col
    }

    private fun welcome(): View {
        val box = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL; gravity = Gravity.CENTER_HORIZONTAL
            setPadding(dp(8), dp(18), dp(8), dp(8))
        }
        box.addView(text("Z", 26f, accentInk, bold = true).apply {
            gravity = Gravity.CENTER; background = round(accent, 30)
        }, LinearLayout.LayoutParams(dp(60), dp(60)))
        box.addView(text("Hi, I'm Zoro", 20f, ink, bold = true).apply { gravity = Gravity.CENTER },
                    lp(top = 12))
        box.addView(text("Ask me anything, or tell me what to do — here on your phone or on " +
            "your PC.", 14f, muted).apply { gravity = Gravity.CENTER }, lp(top = 4, bottom = 14))
        listOf("Play a Telugu song", "Take a photo in 5 seconds",
               "On my PC, open Notepad and write a to-do list",
               "What's the weather in Hyderabad?").forEach { s ->
            box.addView(text(s, 14f, ink).apply {
                setPadding(dp(14), dp(10), dp(14), dp(10))
                background = round(panelC, 14, line)
                setOnClickListener { input.setText(s); input.setSelection(s.length); input.requestFocus() }
            }, LinearLayout.LayoutParams(-1, -2).apply { bottomMargin = dp(8) })
        }
        return box
    }

    private fun composerBar(): View {
        val wrap = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(dp(12), dp(8), dp(12), dp(10))
            setBackgroundColor(panelC)
        }
        // Row 1: where new requests run (this phone / the PC) + attach documents.
        val tools = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL; gravity = Gravity.CENTER_VERTICAL
        }
        onPc = getSharedPreferences("agent", MODE_PRIVATE).getBoolean("run_on_pc", false)
        val seg = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            background = round(bg, 18, line)
            setPadding(dp(3), dp(3), dp(3), dp(3))
        }
        segPhone = segment("📱  Phone") { setTarget(false) }
        segPc = segment("💻  PC") { setTarget(true) }
        seg.addView(segPhone); seg.addView(segPc)
        tools.addView(seg)
        tools.addView(View(this), LinearLayout.LayoutParams(0, 1, 1f))
        tools.addView(pill("📎  Attach") {
            pickDocs.launch(arrayOf("application/pdf",
                "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                "text/*", "application/json"))
        })
        wrap.addView(tools, lp(bottom = 8))
        attachRow = LinearLayout(this).apply { orientation = LinearLayout.VERTICAL; visibility = View.GONE }
        wrap.addView(attachRow, lp(bottom = 6))
        // Row 2: the message box (full width) + round mic / send / stop.
        val bar = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL; gravity = Gravity.BOTTOM
        }
        input = EditText(this).apply {
            hint = "Message Zoro…"
            setHintTextColor(muted); setTextColor(ink); textSize = 15f
            background = round(bg, 22, line)
            setPadding(dp(16), dp(11), dp(16), dp(11))
            minHeight = dp(44); maxLines = 5
            inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_FLAG_MULTI_LINE or
                InputType.TYPE_TEXT_FLAG_CAP_SENTENCES
        }
        bar.addView(input, LinearLayout.LayoutParams(0, -2, 1f))
        micBtn = roundBtn("🎙", accentSoft, ink) { pushToTalk() }
        bar.addView(micBtn, LinearLayout.LayoutParams(dp(44), dp(44)).apply { leftMargin = dp(8) })
        sendBtn = roundBtn("➤", accent, accentInk) { send() }
        bar.addView(sendBtn, LinearLayout.LayoutParams(dp(44), dp(44)).apply { leftMargin = dp(8) })
        stopBtn = roundBtn("■", danger, Color.WHITE) { stopAll() }.apply { visibility = View.GONE }
        bar.addView(stopBtn, LinearLayout.LayoutParams(dp(44), dp(44)).apply { leftMargin = dp(8) })
        wrap.addView(bar)
        renderTarget()
        val outer = LinearLayout(this).apply { orientation = LinearLayout.VERTICAL }
        outer.addView(View(this).apply { setBackgroundColor(line) }, LinearLayout.LayoutParams(-1, dp(1)))
        outer.addView(wrap)
        return outer
    }

    private lateinit var segPhone: TextView
    private lateinit var segPc: TextView
    private lateinit var attachRow: LinearLayout

    private fun segment(label: String, onClick: () -> Unit) = text(label, 13f, muted).apply {
        setPadding(dp(14), dp(7), dp(14), dp(7))
        setOnClickListener { onClick() }
    }

    private fun pill(label: String, onClick: () -> Unit) = text(label, 13f, ink).apply {
        setPadding(dp(14), dp(8), dp(14), dp(8))
        background = round(panelC, 18, line)
        setOnClickListener { onClick() }
    }

    private fun roundBtn(label: String, fill: Int, fg: Int, onClick: () -> Unit) = Button(this).apply {
        text = label; textSize = 17f; isAllCaps = false; stateListAnimator = null
        setTextColor(fg); setPadding(0, 0, 0, 0)
        minWidth = 0; minimumWidth = 0; minHeight = 0; minimumHeight = 0
        background = round(fill, 22)
        setOnClickListener { onClick() }
    }

    private fun setTarget(pc: Boolean) {
        if (pc == onPc) return
        onPc = pc
        getSharedPreferences("agent", MODE_PRIVATE).edit().putBoolean("run_on_pc", onPc).apply()
        renderTarget()
        step(if (onPc) "New requests will run on your PC." else "New requests will run on this phone.")
    }

    private fun renderTarget() {
        listOf(segPhone to !onPc, segPc to onPc).forEach { (v, on) ->
            v.background = if (on) round(panelC, 15, line) else null
            v.setTextColor(if (on) ink else muted)
            v.setTypeface(null, if (on) Typeface.BOLD else Typeface.NORMAL)
        }
        if (::input.isInitialized && !running())
            input.hint = if (onPc) "Ask Zoro to do something on your PC…" else "Message Zoro…"
    }

    private fun renderAttached() {
        attachRow.removeAllViews()
        attachRow.visibility = if (attached.isEmpty()) View.GONE else View.VISIBLE
        attached.toList().forEach { (id, name) ->
            val row = LinearLayout(this).apply {
                orientation = LinearLayout.HORIZONTAL; gravity = Gravity.CENTER_VERTICAL
                setPadding(dp(12), dp(6), dp(6), dp(6))
                background = round(accentSoft, 12)
            }
            row.addView(text("📄  $name", 13f, ink).apply { maxLines = 1
                ellipsize = android.text.TextUtils.TruncateAt.MIDDLE }, LinearLayout.LayoutParams(0, -2, 1f))
            row.addView(text("✕", 15f, muted).apply {
                setPadding(dp(10), dp(2), dp(10), dp(2))
                setOnClickListener { attached.removeAll { it.first == id }; renderAttached() }
            })
            attachRow.addView(row, lp(bottom = 4))
        }
        if (attached.isNotEmpty())
            attachRow.addView(text("Attached files go to your PC when you send.", 12f, muted))
    }

    private fun bubble(s: String, mine: Boolean, tone: Int? = null) {
        val row = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = if (mine) Gravity.END else Gravity.START
        }
        val t = text(s, 15f, ink).apply {
            setPadding(dp(13), dp(9), dp(13), dp(9))
            background = if (mine) round(accent, 18) else round(panelC, 18, tone ?: line)
            if (mine) setTextColor(accentInk)
            setTextIsSelectable(true)
            // A finished site's address opens with a tap.
            if (!mine && android.text.util.Linkify.addLinks(this, android.text.util.Linkify.WEB_URLS)) {
                setLinkTextColor(accent)
                movementMethod = android.text.method.LinkMovementMethod.getInstance()
            }
            maxWidth = (resources.displayMetrics.widthPixels * 0.82).toInt()
        }
        row.addView(t, LinearLayout.LayoutParams(-2, -2))
        messages.addView(row, lp(top = 4, bottom = 4))
        scrollDown()
    }

    private fun step(s: String, color: Int = muted, italic: Boolean = false) {
        val t = text(s, 13f, color).apply {
            setPadding(dp(10), dp(1), dp(4), dp(1))
            if (italic) setTypeface(typeface, Typeface.ITALIC)
        }
        messages.addView(t, lp())
        scrollDown()
    }

    // ---- the task tracker: how far the task is (its stages / plan) + what it's doing now ----
    private var trackCard: LinearLayout? = null
    private var trackTitle: TextView? = null
    private var trackStages: LinearLayout? = null
    private var trackStats: TextView? = null
    private var trackText: TextView? = null
    private var trackLines = listOf<String>()
    private var trackStart = 0L
    private var trackFromJob = false        // stages reported by the PC's build beat the plan
    private var trackStats0 = ""
    private val trackTick = object : Runnable {
        override fun run() {
            trackTitle ?: return
            renderTrackTitle()
            ui.postDelayed(this, 15000)
        }
    }

    private fun renderTrackTitle() {
        val min = (android.os.SystemClock.elapsedRealtime() - trackStart) / 60000
        trackTitle?.text = (if (trackFromJob) "Working on your PC" else "Working on it") +
            if (min > 0) " · $min min" else ""
    }

    private fun ensureTrack() {
        if (trackCard != null) return
        val c = card(accent)
        trackTitle = text("Working on it", 14f, ink, bold = true).also { c.addView(it) }
        trackStages = LinearLayout(this).apply { orientation = LinearLayout.VERTICAL }
            .also { c.addView(it, lp(top = 6)) }
        trackStats = text("", 12f, muted).apply { visibility = View.GONE }.also { c.addView(it, lp(top = 4)) }
        trackText = text("", 12.5f, muted).apply { visibility = View.GONE }.also { c.addView(it, lp(top = 6)) }
        messages.addView(c, lp(top = 6, bottom = 6))
        trackCard = c
        trackLines = emptyList(); trackFromJob = false; trackStats0 = ""
        trackStart = android.os.SystemClock.elapsedRealtime()
        ui.removeCallbacks(trackTick); ui.post(trackTick)
        scrollDown()
    }

    /** Stages with the current one marked: ✓ done, ▶ now, ○ still to do. */
    private fun track(d: JSONObject) {
        val st = d.optJSONArray("stages") ?: return
        if (st.length() == 0) return
        val job = d.optString("kind") == "job"
        if (!job && trackFromJob) return
        val atEnd = !chatScroll.canScrollVertically(1)
        ensureTrack()
        if (job) trackFromJob = true
        renderTrackTitle()
        val at = d.optInt("at", 0)
        val box = trackStages ?: return
        box.removeAllViews()
        for (i in 0 until st.length()) {
            val now = i == at
            val label = st.optString(i) + if (now && d.optString("detail").isNotBlank()) " — ${d.optString("detail")}" else ""
            box.addView(text((if (i < at) "✓  " else if (now) "▶  " else "○  ") + label, 13f,
                if (now) ink else muted, bold = now), lp(top = 2))
        }
        val parts = mutableListOf("Stage ${at + 1} of ${st.length()}")
        if (d.optInt("files") > 0) parts += "${d.optInt("files")} files written"
        if (d.optInt("commands") > 0) parts += "${d.optInt("commands")} commands run"
        trackStats0 = parts.joinToString(" · ")
        trackStats?.apply { text = trackStats0; visibility = View.VISIBLE }
        if (atEnd) scrollDown()
    }

    private fun progress(line: String, data: JSONObject? = null) {
        if (line.isBlank()) return
        val atEnd = !chatScroll.canScrollVertically(1)      // don't pull back someone reading above
        ensureTrack()
        data?.optJSONObject("track")?.let { track(it) }
        if (trackLines.lastOrNull() == line) return
        trackLines = (trackLines + line).takeLast(5)
        trackText?.apply {
            visibility = View.VISIBLE
            text = trackLines.joinToString("\n") { "• " + if (it.length > 140) it.take(140) + "…" else it }
        }
        if (atEnd) scrollDown()
    }

    private fun endJob(state: String) {
        val t = trackTitle ?: return
        ui.removeCallbacks(trackTick)
        val min = (android.os.SystemClock.elapsedRealtime() - trackStart) / 60000
        t.text = when (state) { "FAILED" -> "Stopped with a problem"; "CANCELLED" -> "Stopped"; else -> "Finished" } +
            if (min > 0) " · $min min" else ""
        trackTitle = null; trackText = null; trackStages = null; trackStats = null; trackCard = null
    }

    /** The user's own words: the server adds the attached documents' text after them. */
    private fun ownWords(prompt: String) =
        prompt.substringBefore("\n\nThe user attached ").trim()

    private fun scrollDown() = chatScroll.post { chatScroll.fullScroll(View.FOCUS_DOWN) }

    private fun running() = taskId.isNotEmpty() && taskState !in TERMINAL

    private fun syncButtons() {
        val r = running()
        stopBtn.visibility = if (r) View.VISIBLE else View.GONE
        input.hint = when {
            r -> "Tell Zoro something about this task…"
            onPc -> "Ask Zoro to do something on your PC…"
            else -> "Message Zoro…"
        }
    }

    private fun send() {
        val s = input.text.toString().trim()
        if (attached.isNotEmpty() && !running()) {
            input.setText("")
            sendDocsToPc(s)
            return
        }
        if (s.isEmpty()) return
        input.setText("")
        say(s, typed = true)
    }

    /** Attached documents always go to the PC (Claude Code builds from them there). */
    private fun sendDocsToPc(s: String) {
        val files = attached.map { it.first }
        val names = attached.joinToString(", ") { it.second }
        attached.clear(); renderAttached()
        val ask = s.ifEmpty { "Analyse the attached requirements and build the project." }
        bubble("💻 $ask\n📎 $names", mine = true)
        sendBtn.isEnabled = false
        ZoroApi.startOnPc(this, ask, files) { id, err ->
            ui.post {
                sendBtn.isEnabled = true
                if (id.isNullOrEmpty()) bubble("Couldn't start it on your PC: $err", mine = false, tone = danger)
                else { bubble("On it, on your PC.", mine = false); adopt(id, shown = ask) }
            }
        }
    }

    private fun uploadDoc(uri: android.net.Uri) {
        val name = runCatching {
            contentResolver.query(uri, arrayOf(android.provider.OpenableColumns.DISPLAY_NAME),
                null, null, null)?.use { c -> if (c.moveToFirst()) c.getString(0) else null }
        }.getOrNull() ?: "document"
        step("Uploading $name…")
        Thread {
            val bytes = runCatching {
                contentResolver.openInputStream(uri)?.use { it.readBytes() }
            }.getOrNull()
            when {
                bytes == null -> ui.post { step("Couldn't read $name", danger) }
                bytes.size > 25 * 1024 * 1024 -> ui.post { step("$name is over 25 MB", danger) }
                else -> ZoroApi.upload(this, name, bytes) { id, err ->
                    ui.post {
                        if (id.isNullOrEmpty()) step("Couldn't upload $name: $err", danger)
                        else {
                            attached += id to name
                            renderAttached()
                        }
                    }
                }
            }
        }.start()
    }

    /** One turn of the conversation (typed or push-to-talk). */
    private fun say(s: String, typed: Boolean) {
        // "Run on PC": a NEW request goes to the PC ("PC: ..." — the server routes it);
        // words about a running task stay with that task.
        val toPc = onPc && !running()
        bubble((if (toPc) "💻 " else "") + (if (typed) s else "🎙 $s"), mine = true)
        sendBtn.isEnabled = false
        ZoroApi.turn(this, if (toPc) "PC: $s" else s) { turn, err ->
            ui.post {
                sendBtn.isEnabled = true
                when {
                    err == "signed out" -> { Auth.clear(this); show("signin", "Signed out — please sign in again") }
                    err != null -> bubble("Couldn't reach Zoro: $err", mine = false, tone = danger)
                    turn != null -> {
                        if (turn.reply.isNotBlank()) bubble(turn.reply, mine = false)
                        val newTask = turn.intent in setOf("new_task", "replace") && turn.taskId.isNotEmpty()
                        if (newTask && (turn.taskId != taskId || !running())) adopt(turn.taskId, shown = s)
                    }
                }
            }
        }
    }

    /** Follow a task in the chat; shows what Zoro understood when it differs from the words. */
    private fun adopt(id: String, shown: String?) {
        endJob("")
        taskId = id; taskState = "RUNNING"; lastResult = ""
        shownTasks += id
        syncButtons(); refreshStatus()
        ZoroApi.task(this, id) { t ->
            ui.post {
                if (t == null || id != taskId) return@post
                val prompt = ownWords(t.optString("prompt"))
                if (shown == null && prompt.isNotBlank()) bubble("🎙 $prompt", mine = true)
                else if (shown != null && prompt.isNotBlank() && prompt.trim() != shown.trim())
                    step("Understood: $prompt", italic = true)
                // Opened in the middle of a long job: its latest steps, not an empty chat.
                if (t.optString("state") !in TERMINAL) {
                    t.optJSONObject("track")?.let { track(it) }
                    t.optJSONArray("progress")?.let { a ->
                        for (i in 0 until a.length()) progress(a.optString(i))
                    }
                }
                applyState(t.optString("state"), t.optString("summary"), t.optString("error"))
            }
        }
    }

    private fun onServerEvent(ev: JSONObject) {
        val id = ev.optString("task_id")
        val kind = ev.optString("kind")
        val detail = ev.optString("detail")
        val data = ev.optJSONObject("data") ?: JSONObject()
        if (id.isEmpty()) return
        if (id != taskId) {
            // A task started by voice / hands-free (or the notification): follow it.
            if (running() || id in shownTasks || kind == "state" && detail in TERMINAL) return
            adopt(id, shown = null)
            return
        }
        when (kind) {
            "state" -> applyState(detail, data.optString("summary"), data.optString("error"))
            // What it's doing, in words, inside the task's card (the reason, not "tap").
            "note" -> if (detail.isNotBlank() && !INTERNAL.containsMatchIn(detail)) progress(detail)
            "progress" -> progress(detail, data)
            "track" -> track(data)
            "tool" -> progress(prettyTool(detail) + data.optString("thought").trim()
                .split(Regex("(?<=[.!?])\\s")).first().take(140).let { if (it.isEmpty()) "" else " — $it" })
            "action" -> progress(doing(data.optString("type"), data.optString("thought"), detail))
            "approval" -> step("Approval needed: $detail", warn)
            "ask_user" -> bubble(detail.replace(" | ", "\n"), mine = false, tone = accent)
        }
    }

    private fun doing(type: String, thought: String, label: String): String {
        val verb = when (type) {
            "tap", "tap_xy" -> "Click"; "double_tap" -> "Double-click"; "type" -> "Type"
            "enter" -> "Enter"; "scroll", "swipe" -> "Scroll"; "open_app" -> "Open"; "back" -> "Back"
            "wait" -> "Wait"; "call_tool" -> "Look up"; "done" -> "Finishing"; "" -> ""
            else -> type.replace('_', ' ').replaceFirstChar { it.uppercase() }
        }
        val why = thought.trim().split(Regex("(?<=[.!?])\\s")).first().take(150)
        return when {
            verb.isEmpty() -> label
            why.isNotEmpty() -> "$verb: $why"
            else -> "$verb: ${label.substringAfter(' ', label).take(120)}"
        }
    }

    private fun prettyTool(d: String): String =
        Regex("""^call ([\w.\-]+)\((.*)\) -> (ok|error)""").find(d)?.let {
            val (name, _, res) = it.destructured
            "$name ${if (res == "ok") "✓" else "✗"}"
        } ?: d

    private fun applyState(state: String, summary: String, error: String) {
        if (state.isEmpty()) return
        taskState = state
        val isResult = state in TERMINAL || (state == "WAITING_FOR_USER" && summary.isNotBlank())
        if (isResult) {
            endJob(state)
            val txt = clean(summary.ifBlank { error.ifBlank { state.lowercase() } })
            val key = "$taskId|$state|$txt"
            if (key != lastResult) {
                lastResult = key
                val ok = state == "COMPLETED" || state == "WAITING_FOR_USER"
                bubble(txt, mine = false, tone = if (ok) accent else if (state == "CANCELLED") muted else danger)
            }
            if (state == "WAITING_FOR_USER") taskState = "COMPLETED"
        }
        syncButtons(); refreshStatus()
    }

    private fun clean(s: String) =
        s.replace(Regex("""^\s*\[(OK|FAIL|FAILED|PARTIAL|DONE)]\s*"""), "")
            .replace(Regex("""^\s*\[UNVERIFIED]\s*"""), "Not confirmed yet — please check:\n")

    private fun stopAll() {
        ZoroApi.stop(this) { ok -> ui.post { if (!ok) toast("Couldn't reach the server") } }
        step("Stopping…", warn)
    }

    // ---- approvals / questions (pinned above the composer) ----
    private fun renderCards() {
        val svc = AgentAccessibilityService.instance
        val approval = svc?.pendingApproval
        val question = svc?.pendingQuestion
        val sig = (approval?.optString("task_id") ?: "") + "|" + (approval?.optString("reason") ?: "") +
            "|" + (question?.toString()?.hashCode() ?: 0)
        if (sig == cardSig) return                     // unchanged: keep what the user is typing
        cardSig = sig
        cardArea.removeAllViews()
        if (svc == null) return
        if (approval != null) {
            val risk = approval.optInt("risk_level", 0)
            val card = card(if (risk >= 4) danger else warn)
            card.addView(text(approval.optString("title").ifBlank { "Approval needed" }, 15f, ink, bold = true))
            val body = listOf(approval.optString("summary"), approval.optString("reason"))
                .filter { it.isNotBlank() }.joinToString("\n")
            if (body.isNotBlank()) card.addView(text(body, 13f, muted), lp(top = 4))
            val code = approval.optString("code")
            if (code.isNotBlank()) card.addView(text(code.take(1500), 12f, ink).apply {
                typeface = Typeface.MONOSPACE; background = round(bg, 8)
                setPadding(dp(8), dp(6), dp(8), dp(6)) }, lp(top = 6))
            val row = LinearLayout(this).apply { orientation = LinearLayout.HORIZONTAL }
            row.addView(button(if (risk >= 4) "I'll take over" else "Approve", "primary") {
                svc.answerApproval(true); cardSig = "" })
            row.addView(button("Deny") { svc.answerApproval(false); cardSig = "" },
                        LinearLayout.LayoutParams(-2, -2).apply { leftMargin = dp(8) })
            if (risk >= 4) row.addView(button("Done paying — resume") { svc.resumeFromHandoff() },
                        LinearLayout.LayoutParams(-2, -2).apply { leftMargin = dp(8) })
            card.addView(row, lp(top = 10))
            cardArea.addView(card, lp(top = 6, bottom = 6))
        }
        if (question != null) {
            val q = question.optJSONArray("questions")?.optString(0) ?: "Zoro needs more information."
            val card = card(accent)
            card.addView(text(q, 15f, ink, bold = true))
            val choices = question.optJSONArray("choices")?.optJSONArray(0)
            if (choices != null && choices.length() > 0) {
                val wrap = LinearLayout(this).apply { orientation = LinearLayout.VERTICAL }
                for (i in 0 until choices.length()) {
                    val opt = choices.optString(i)
                    if (opt.isNotBlank()) wrap.addView(button(opt) {
                        svc.answerClarification(opt); bubble(opt, mine = true); cardSig = "" }, lp(top = 6))
                }
                card.addView(wrap)
            }
            val ans = field("Type your answer…").apply { imeOptions = EditorInfo.IME_ACTION_SEND }
            val sendAns = {
                val a = ans.text.toString().trim()
                if (a.isNotEmpty()) { svc.answerClarification(a); bubble(a, mine = true); cardSig = "" }
            }
            ans.setOnEditorActionListener { _, id, _ -> if (id == EditorInfo.IME_ACTION_SEND) { sendAns(); true } else false }
            val row = LinearLayout(this).apply { orientation = LinearLayout.HORIZONTAL }
            row.addView(ans, LinearLayout.LayoutParams(0, -2, 1f))
            row.addView(button("Answer", "primary") { sendAns() },
                        LinearLayout.LayoutParams(-2, -2).apply { leftMargin = dp(6) })
            card.addView(row, lp(top = 8))
            cardArea.addView(card, lp(top = 6, bottom = 6))
        }
    }

    private fun card(edge: Int) = LinearLayout(this).apply {
        orientation = LinearLayout.VERTICAL
        setPadding(dp(14), dp(12), dp(14), dp(12))
        background = round(panelC, 14, edge)
    }

    // ---- setup checklist (only what's missing) ----
    private fun refreshSetup() {
        if (!::setupCard.isInitialized) return
        setupCard.removeAllViews()
        val missing = mutableListOf<Triple<String, String, () -> Unit>>()
        if (AgentAccessibilityService.instance == null) missing += Triple(
            "Let Zoro use this phone", "Turn on \"OnePiece Controller\" in Accessibility so Zoro can tap and type for you.",
            { startActivity(Intent(Settings.ACTION_ACCESSIBILITY_SETTINGS)) })
        if (!hasMic()) missing += Triple("Microphone", "So you can talk to Zoro.", { askMic() })
        val pm = getSystemService(Context.POWER_SERVICE) as PowerManager
        if (!pm.isIgnoringBatteryOptimizations(packageName)) missing += Triple(
            "Keep Zoro running", "Set battery to \"Unrestricted\" / \"No restrictions\" for OnePiece, " +
                "or the phone may close Zoro in the background.",
            { startActivity(Intent(Settings.ACTION_IGNORE_BATTERY_OPTIMIZATION_SETTINGS)) })
        setupCard.visibility = if (missing.isEmpty()) View.GONE else View.VISIBLE
        if (missing.isEmpty()) return
        setupCard.addView(text("Finish setting up", 15f, ink, bold = true), lp(bottom = 6))
        for ((title, why, act) in missing) {
            val row = LinearLayout(this).apply {
                orientation = LinearLayout.HORIZONTAL; gravity = Gravity.CENTER_VERTICAL }
            val col = LinearLayout(this).apply { orientation = LinearLayout.VERTICAL }
            col.addView(text(title, 14f, ink, bold = true))
            col.addView(text(why, 12f, muted))
            row.addView(col, LinearLayout.LayoutParams(0, -2, 1f))
            row.addView(button("Open") { act() }, LinearLayout.LayoutParams(-2, -2).apply { leftMargin = dp(8) })
            setupCard.addView(row, lp(top = 6, bottom = 4))
        }
    }

    // ---- settings ----
    private fun settings(): ScrollView = ScrollView(this).apply { isFillViewport = true }

    private fun fillSettings() {
        val col = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(dp(16), dp(14), dp(16), dp(24))
        }
        fun section(title: String, vararg views: View) {
            val c = card(line)
            c.addView(text(title, 15f, ink, bold = true), lp(bottom = 6))
            views.forEach { c.addView(it, lp(top = 4)) }
            col.addView(c, lp(bottom = 12))
        }
        section("Account",
            text(if (Auth.user(this).isNotBlank()) "Signed in as ${Auth.user(this)}" else "Signed in (pairing code)", 13f, muted),
            button("Sign out") {
                ZoroApi.logout(this) { ui.post {
                    AgentAccessibilityService.instance?.reconnect()
                    events?.stop(); taskId = ""; show("signin") } }
            })
        val svc = AgentAccessibilityService.instance
        section("Phone control",
            text(if (svc != null) "On — Zoro can tap and type for you. It always stops before payments " +
                "and sign-ins and hands them to you." else "Off — turn on \"OnePiece Controller\" in Accessibility.", 13f, muted),
            button("Accessibility settings") { startActivity(Intent(Settings.ACTION_ACCESSIBILITY_SETTINGS)) })
        val prefs = getSharedPreferences("agent", MODE_PRIVATE)
        val wakeOn = prefs.getBoolean("wake_on", false)
        val wakeState = text(when {
            wakeOn -> "On — say \"Hey Zoro\" any time."
            com.quantumleap.agent.service.HeyZoro.modelReady(this) -> "Off."
            else -> "Off. Turning it on downloads a 41 MB speech model once (Wi-Fi recommended)."
        }, 13f, if (wakeOn) accent else muted)
        val wakeBtn = button(if (wakeOn) "Turn off" else "Turn on", if (wakeOn) "ghost" else "primary") {
            if (prefs.getBoolean("wake_on", false)) {
                AgentForegroundService.wakeOff(this); toast("\"Hey Zoro\" off")
            } else {
                if (!hasMic()) { askMic(); return@button }
                prefs.edit().remove("pv_key").apply()          // the free offline "Hey Zoro"
                AgentForegroundService.wakeOn(this); toast("\"Hey Zoro\" starting…")
            }
            ui.postDelayed({ fillSettings() }, 300)
        }
        section("Hey Zoro",
            text("Say \"Hey Zoro\" to start talking hands-free, like on the desktop. It works " +
                "offline: the phone listens only for those words, and nothing is sent until you " +
                "say them. Uses some battery while on.", 13f, muted), wakeState, wakeBtn)
        // ---- Only my voice ----
        val vpState = text("Checking…", 13f, muted)
        val vpRecord = button("Record a sample", "primary") { recordVoiceSample(vpState) }
        val vpForget = button("Forget my voice") {
            ZoroApi.voiceprintClear(this) { ok -> ui.post {
                toast(if (ok) "Voice forgotten — Zoro answers anyone again" else "Couldn't reach the server")
                showVoiceprint(vpState) } }
        }
        val vpRow = LinearLayout(this).apply { orientation = LinearLayout.HORIZONTAL }
        vpRow.addView(vpRecord)
        vpRow.addView(vpForget, LinearLayout.LayoutParams(-2, -2).apply { leftMargin = dp(8) })
        section("Only my voice",
            text("Zoro listens only to you in voice conversations; other people's speech is " +
                "ignored and never transcribed. Your voiceprint is shared with the desktop app. " +
                "Add 3 samples recorded on this phone for the best results. Only numbers are " +
                "kept, never the recording.", 13f, muted), vpState, vpRow)
        showVoiceprint(vpState)
        section("Emergency stop",
            text("Stops everything Zoro is doing on your devices.", 13f, muted),
            button("Stop everything", "danger") { stopAll(); show("chat") })
        section("About",
            text("Server: ${Auth.httpUrl(this)}\nThis phone: ${Auth.deviceId}", 12f, muted))
        settingsView.removeAllViews()
        settingsView.addView(col)
    }

    // ------------------------------------------------------------------ voiceprint
    private fun showVoiceprint(label: TextView) {
        ZoroApi.voiceprintClips(this) { r -> ui.post {
            val (mine, all) = r ?: (-1 to -1)
            label.setTextColor(if (mine > 0) accent else if (all > 0) ink else muted)
            label.text = when {
                r == null -> "Couldn't reach the server."
                all == 0 -> "Off — Zoro answers anyone who talks to it."
                mine == 0 -> "On, using your desktop's samples — but this phone's mic sounds " +
                    "different, so other voices can slip through. Record 3 samples here."
                mine < 3 -> "On — $mine sample${if (mine == 1) "" else "s"} from this phone. " +
                    "Record ${3 - mine} more for the best accuracy."
                else -> "On — $mine samples from this phone. Zoro answers only your voice."
            }
        } }
    }

    private val SAMPLE_LINE = "Hey Zoro, what's the weather in Hyderabad today? Then play a " +
        "Telugu song and remind me to call home at seven."

    /** Record ~6 s of the user reading a sentence (16 kHz mono PCM16) and add it. The
     *  "Hey Zoro" listener is paused meanwhile (one app can't share the mic with itself). */
    @android.annotation.SuppressLint("MissingPermission")   // checked just below
    private fun recordVoiceSample(label: TextView) {
        if (!hasMic()) { askMic(); return }
        val prefs = getSharedPreferences("agent", MODE_PRIVATE)
        val wakeWasOn = prefs.getBoolean("wake_on", false)
        if (wakeWasOn) AgentForegroundService.wakeOff(this)
        label.setTextColor(ink)
        label.text = "Read aloud now:\n\"$SAMPLE_LINE\""
        Thread {
            var pcm: ByteArray? = null
            var err: String? = null
            var prevMode: Int? = null
            try {
                Thread.sleep(if (wakeWasOn) 600 else 200)        // let the listener let go
                val rate = 16000
                val min = android.media.AudioRecord.getMinBufferSize(rate,
                    android.media.AudioFormat.CHANNEL_IN_MONO, android.media.AudioFormat.ENCODING_PCM_16BIT)
                // The SAME mic path the conversation streams from (echo-cancelled voice
                // call audio): a print made on a different path doesn't match it well.
                val am = getSystemService(AUDIO_SERVICE) as android.media.AudioManager
                prevMode = am.mode
                am.mode = android.media.AudioManager.MODE_IN_COMMUNICATION
                val rec = android.media.AudioRecord(android.media.MediaRecorder.AudioSource.VOICE_COMMUNICATION,
                    rate, android.media.AudioFormat.CHANNEL_IN_MONO,
                    android.media.AudioFormat.ENCODING_PCM_16BIT, maxOf(min, rate))
                val out = java.io.ByteArrayOutputStream()
                val buf = ByteArray(3200)
                rec.startRecording()
                val end = System.currentTimeMillis() + 7000
                while (System.currentTimeMillis() < end) {
                    val n = rec.read(buf, 0, buf.size)
                    if (n > 0) out.write(buf, 0, n)
                    val left = ((end - System.currentTimeMillis()) / 1000).toInt() + 1
                    ui.post { label.text = "Read aloud now ($left s):\n\"$SAMPLE_LINE\"" }
                }
                rec.stop(); rec.release()
                pcm = out.toByteArray()
            } catch (e: Exception) { err = e.message ?: "the microphone failed" }
            if (prevMode != null) (getSystemService(AUDIO_SERVICE) as android.media.AudioManager).mode = prevMode!!
            if (wakeWasOn) ui.post { AgentForegroundService.wakeOn(this) }
            val audio = pcm
            if (audio == null) { ui.post { label.text = "Recording failed: $err" }; return@Thread }
            ui.post { label.text = "Saving…" }
            ZoroApi.voiceprintAdd(this, audio) { n, e -> ui.post {
                if (n == null) { label.setTextColor(danger); label.text = "Couldn't save: $e" }
                else { toast("Sample $n saved"); showVoiceprint(label) }
            } }
        }.start()
    }

    // ------------------------------------------------------------------ voice (push-to-talk)
    private fun pushToTalk() {
        if (!hasMic()) { askMic(); return }
        if (listening) return
        if (!SpeechRecognizer.isRecognitionAvailable(this)) { toast("Speech recognition isn't available"); return }
        listening = true
        micBtn.text = "●"; micBtn.background = round(danger, 22); micBtn.setTextColor(Color.WHITE)
        val rec = SpeechRecognizer.createSpeechRecognizer(this)
        val done = { rec.destroy(); listening = false; micBtn.text = "🎙"; micBtn.background = round(accentSoft, 22); micBtn.setTextColor(ink) }
        rec.setRecognitionListener(object : RecognitionListener {
            override fun onResults(results: Bundle?) {
                val best = results?.getStringArrayList(SpeechRecognizer.RESULTS_RECOGNITION)?.firstOrNull()
                done()
                if (best.isNullOrBlank()) toast("Didn't catch that") else say(best, typed = false)
            }
            override fun onError(error: Int) { done(); toast("Didn't catch that") }
            override fun onReadyForSpeech(params: Bundle?) {}
            override fun onBeginningOfSpeech() {}
            override fun onEndOfSpeech() {}
            override fun onRmsChanged(rmsdB: Float) {}
            override fun onBufferReceived(buffer: ByteArray?) {}
            override fun onPartialResults(partialResults: Bundle?) {}
            override fun onEvent(eventType: Int, params: Bundle?) {}
        })
        try {
            rec.startListening(Intent(RecognizerIntent.ACTION_RECOGNIZE_SPEECH).apply {
                putExtra(RecognizerIntent.EXTRA_LANGUAGE_MODEL, RecognizerIntent.LANGUAGE_MODEL_FREE_FORM)
                putExtra(RecognizerIntent.EXTRA_LANGUAGE, Locale.getDefault())
            })
        } catch (e: Exception) { done(); toast("Couldn't start the mic") }
    }

    private fun hasMic() = ContextCompat.checkSelfPermission(
        this, Manifest.permission.RECORD_AUDIO) == PackageManager.PERMISSION_GRANTED

    private fun askMic() = ActivityCompat.requestPermissions(this, arrayOf(Manifest.permission.RECORD_AUDIO), 1)

    override fun onRequestPermissionsResult(code: Int, perms: Array<out String>, res: IntArray) {
        super.onRequestPermissionsResult(code, perms, res)
        refreshSetup()
    }

    private fun toast(msg: String) = Toast.makeText(this, msg, Toast.LENGTH_SHORT).show()

    companion object {
        private val TERMINAL = setOf("COMPLETED", "FAILED", "CANCELLED")
        // Bookkeeping notes the user doesn't need to read.
        private val INTERNAL = Regex("^(fast lane|OCR|validate|intent analyzed|plan created|executor:|" +
            "research: guide|no screenshot|learned a playbook|user feedback|software lane|scroll had)", RegexOption.IGNORE_CASE)
    }
}
