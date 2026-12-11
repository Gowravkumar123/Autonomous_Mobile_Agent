package com.quantumleap.agent.service

import android.content.Context
import android.util.Log
import okhttp3.OkHttpClient
import okhttp3.Request
import org.vosk.Model
import org.vosk.Recognizer
import org.vosk.android.RecognitionListener
import org.vosk.android.SpeechService
import java.io.File
import java.security.MessageDigest
import java.util.concurrent.TimeUnit
import java.util.zip.ZipInputStream

/**
 * "Hey Zoro" on the phone - the same free, offline wake word as the desktop app (Vosk small
 * English model, ~41 MB, downloaded once and checked against a pinned SHA-256). The phone
 * listens ONLY for "hey zorro" (the model has no word "Zoro"; "zorro" sounds the same);
 * no audio leaves the phone until the wake word starts a conversation.
 */
class HeyZoro(private val ctx: Context, private val onWake: () -> Unit,
              private val onState: (String) -> Unit) {

    private var speech: SpeechService? = null
    private var model: Model? = null
    @Volatile private var fired = false

    val running: Boolean get() = speech != null

    /** Off the main thread: make sure the model is on the phone (download + verify once). */
    fun prepare(progress: (Int) -> Unit = {}): File {
        val dir = File(ctx.filesDir, MODEL_DIR)
        if (File(dir, "am/final.mdl").exists() && File(dir, ".ok").exists()) return dir
        onState("Downloading the wake-word model (41 MB, once)…")
        val tmp = File(ctx.cacheDir, "vosk.zip")
        val http = OkHttpClient.Builder().readTimeout(60, TimeUnit.SECONDS).build()
        http.newCall(Request.Builder().url(MODEL_URL).build()).execute().use { r ->
            if (!r.isSuccessful) throw IllegalStateException("model download failed (${r.code})")
            val body = r.body ?: throw IllegalStateException("model download was empty")
            val total = body.contentLength().coerceAtLeast(1)
            val md = MessageDigest.getInstance("SHA-256")
            body.byteStream().use { inp -> tmp.outputStream().use { out ->
                val buf = ByteArray(64 * 1024)
                var done = 0L
                var last = -1
                while (true) {
                    val n = inp.read(buf)
                    if (n < 0) break
                    md.update(buf, 0, n); out.write(buf, 0, n); done += n
                    val pct = (done * 100 / total).toInt()
                    if (pct != last) { last = pct; progress(pct) }
                }
            } }
            val hex = md.digest().joinToString("") { "%02x".format(it) }
            if (hex != MODEL_SHA256) {
                tmp.delete()
                throw IllegalStateException("the wake-word model failed its checksum - not used")
            }
        }
        dir.deleteRecursively(); dir.mkdirs()
        val root = "vosk-model-small-en-us-0.15/"
        ZipInputStream(tmp.inputStream()).use { zip ->
            while (true) {
                val e = zip.nextEntry ?: break
                if (!e.name.startsWith(root)) continue
                val rel = e.name.removePrefix(root)
                if (rel.isEmpty() || rel.contains("..")) continue
                val f = File(dir, rel)
                if (e.isDirectory) f.mkdirs()
                else { f.parentFile?.mkdirs(); f.outputStream().use { zip.copyTo(it) } }
            }
        }
        tmp.delete()
        File(dir, ".ok").writeText(MODEL_SHA256)
        return dir
    }

    /** Off the main thread. Starts listening (holds the mic until [stop]). */
    fun start() {
        if (speech != null) return
        val dir = prepare()
        val m = model ?: Model(dir.absolutePath).also { model = it }
        val rec = Recognizer(m, 16000f, GRAMMAR)
        fired = false
        val s = SpeechService(rec, 16000f)
        s.startListening(object : RecognitionListener {
            override fun onPartialResult(hypothesis: String?) = check(hypothesis)
            override fun onResult(hypothesis: String?) { check(hypothesis); fired = false }
            override fun onFinalResult(hypothesis: String?) = check(hypothesis)
            override fun onError(e: Exception?) { Log.w(TAG, "listen error: ${e?.message}"); onState("error") }
            override fun onTimeout() {}
        })
        speech = s
        onState("listening")
    }

    private fun check(json: String?) {
        if (fired || json.isNullOrBlank()) return
        if (WAKE.containsMatchIn(json.lowercase())) {
            fired = true
            Log.i(TAG, "wake word heard")
            onWake()
        }
    }

    /** Release the mic (the conversation / push-to-talk needs it). */
    fun stop() {
        speech?.let { runCatching { it.stop() }; runCatching { it.shutdown() } }
        speech = null
    }

    fun close() {
        stop()
        model?.close(); model = null
    }

    companion object {
        private const val TAG = "HeyZoro"
        private const val MODEL_DIR = "vosk-small-en-us-0.15"
        private const val MODEL_URL =
            "https://alphacephei.com/vosk/models/vosk-model-small-en-us-0.15.zip"
        private const val MODEL_SHA256 =
            "30f26242c4eb449f948e42cb302dd7a686cb29a3423a8367f99ff41780942498"
        // Same as the desktop: the full "hey zorro" is required.
        private val WAKE = Regex("""\bhey zorro\b""")
        private const val GRAMMAR = """["hey zorro", "zorro", "[unk]"]"""

        fun modelReady(ctx: Context) = File(File(ctx.filesDir, MODEL_DIR), ".ok").exists()
    }
}
