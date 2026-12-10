package com.quantumleap.agent.ui

import android.Manifest
import android.annotation.SuppressLint
import android.app.KeyguardManager
import android.content.ContentValues
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.graphics.Color
import android.graphics.Typeface
import android.graphics.drawable.GradientDrawable
import android.media.AudioManager
import android.media.ToneGenerator
import android.os.Build
import android.os.Bundle
import android.os.Environment
import android.os.Handler
import android.os.Looper
import android.provider.MediaStore
import android.util.Log
import android.view.Gravity
import android.view.WindowManager
import android.widget.Button
import android.widget.FrameLayout
import android.widget.TextView
import androidx.appcompat.app.AppCompatActivity
import androidx.camera.core.CameraSelector
import androidx.camera.core.ImageCapture
import androidx.camera.core.ImageCaptureException
import androidx.camera.core.Preview
import androidx.camera.lifecycle.ProcessCameraProvider
import androidx.camera.video.FallbackStrategy
import androidx.camera.video.FileOutputOptions
import androidx.camera.video.MediaStoreOutputOptions
import androidx.camera.video.PendingRecording
import androidx.camera.video.Quality
import androidx.camera.video.QualitySelector
import androidx.camera.video.Recorder
import androidx.camera.video.Recording
import androidx.camera.video.VideoCapture
import androidx.camera.video.VideoRecordEvent
import androidx.camera.view.PreviewView
import androidx.core.content.ContextCompat
import org.json.JSONArray
import org.json.JSONObject
import java.io.File
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale
import java.util.UUID
import java.util.concurrent.CompletableFuture
import java.util.concurrent.ConcurrentHashMap
import java.util.concurrent.TimeUnit
import java.util.concurrent.TimeoutException

/**
 * "Take a photo in 5 seconds" / "record a 10 second video": opens the camera ONLY for that
 * request, with the live preview, a visible countdown (and beeps) and a Cancel button, then
 * saves to Pictures/Zoro or Movies/Zoro and closes. Nothing is uploaded.
 */
class CameraCaptureActivity : AppCompatActivity() {

    private lateinit var previewView: PreviewView
    private lateinit var countText: TextView
    private val main = Handler(Looper.getMainLooper())
    private var requestId = ""
    private var mode = "photo"
    private var delayS = 3
    private var durationS = 10
    private var facing = "back"
    private var imageCapture: ImageCapture? = null
    private var videoCapture: VideoCapture<Recorder>? = null
    private var recording: Recording? = null
    private var finished = false
    private var askingPermission = false
    private var tones: ToneGenerator? = null

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        window.addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
        requestId = intent.getStringExtra(EXTRA_ID) ?: ""
        mode = intent.getStringExtra(EXTRA_MODE) ?: "photo"
        delayS = intent.getIntExtra(EXTRA_DELAY, 3)
        durationS = intent.getIntExtra(EXTRA_DURATION, 10)
        facing = intent.getStringExtra(EXTRA_FACING) ?: "back"
        buildUi()
        tones = try { ToneGenerator(AudioManager.STREAM_NOTIFICATION, 70) } catch (_: Exception) { null }

        val needed = mutableListOf<String>()
        if (!granted(Manifest.permission.CAMERA)) needed += Manifest.permission.CAMERA
        if (mode == "video" && !granted(Manifest.permission.RECORD_AUDIO)) needed += Manifest.permission.RECORD_AUDIO
        if (needed.isEmpty()) startCamera()
        else { askingPermission = true; requestPermissions(needed.toTypedArray(), 7) }
    }

    private fun granted(p: String) =
        ContextCompat.checkSelfPermission(this, p) == PackageManager.PERMISSION_GRANTED

    override fun onRequestPermissionsResult(code: Int, perms: Array<out String>, results: IntArray) {
        super.onRequestPermissionsResult(code, perms, results)
        askingPermission = false
        if (granted(Manifest.permission.CAMERA)) startCamera()
        else done(false, "camera permission was not given to the OnePiece app")
    }

    private fun buildUi() {
        val root = FrameLayout(this).apply { setBackgroundColor(Color.BLACK) }
        previewView = PreviewView(this).apply { scaleType = PreviewView.ScaleType.FILL_CENTER }
        root.addView(previewView, FrameLayout.LayoutParams(-1, -1))
        val chip = TextView(this).apply {
            text = if (mode == "video") "Video · ${durationS}s" else "Photo"
            setTextColor(Color.WHITE)
            textSize = 13f
            setTypeface(typeface, Typeface.BOLD)
            setPadding(dp(12), dp(5), dp(12), dp(5))
            background = GradientDrawable().apply {
                cornerRadius = dp(20).toFloat(); setColor(0x8C000000.toInt()) }
        }
        root.addView(chip, FrameLayout.LayoutParams(-2, -2, Gravity.TOP or Gravity.START).apply {
            setMargins(dp(16), dp(40), 0, 0) })
        countText = TextView(this).apply {
            setTextColor(Color.WHITE)
            textSize = 96f
            setTypeface(typeface, Typeface.BOLD)
            setShadowLayer(16f, 0f, 2f, Color.BLACK)
            gravity = Gravity.CENTER
        }
        root.addView(countText, FrameLayout.LayoutParams(-1, -1))
        val cancel = Button(this).apply {
            text = "Cancel"
            setOnClickListener { cancel() }
        }
        root.addView(cancel, FrameLayout.LayoutParams(-2, -2, Gravity.BOTTOM or Gravity.CENTER_HORIZONTAL).apply {
            bottomMargin = dp(48) })
        setContentView(root)
        countText.text = "…"
    }

    private fun dp(v: Int) = (v * resources.displayMetrics.density).toInt()

    private fun startCamera() {
        val future = ProcessCameraProvider.getInstance(this)
        future.addListener({
            try {
                val provider = future.get()
                val front = CameraSelector.DEFAULT_FRONT_CAMERA
                val back = CameraSelector.DEFAULT_BACK_CAMERA
                val want = if (facing == "back") back else front
                val selector = when {
                    provider.hasCamera(want) -> want
                    provider.hasCamera(if (want == back) front else back) -> if (want == back) front else back
                    else -> return@addListener done(false, "no camera found on this phone")
                }
                val preview = Preview.Builder().build().also { it.setSurfaceProvider(previewView.surfaceProvider) }
                provider.unbindAll()
                if (mode == "video") {
                    val recorder = Recorder.Builder().setQualitySelector(QualitySelector.from(
                        Quality.HD, FallbackStrategy.lowerQualityOrHigherThan(Quality.SD))).build()
                    videoCapture = VideoCapture.withOutput(recorder)
                    provider.bindToLifecycle(this, selector, preview, videoCapture)
                } else {
                    imageCapture = ImageCapture.Builder()
                        .setCaptureMode(ImageCapture.CAPTURE_MODE_MINIMIZE_LATENCY).build()
                    provider.bindToLifecycle(this, selector, preview, imageCapture)
                }
                countdown(delayS)
            } catch (e: Exception) {
                Log.e(TAG, "camera start failed", e)
                done(false, "could not open the camera: ${e.message}")
            }
        }, ContextCompat.getMainExecutor(this))
    }

    private fun countdown(left: Int) {
        if (finished) return
        if (left <= 0) { shoot(); return }
        countText.text = left.toString()
        if (left <= 3) beep(120)
        main.postDelayed({ countdown(left - 1) }, 1000)
    }

    private fun beep(ms: Int) {
        try { tones?.startTone(ToneGenerator.TONE_PROP_BEEP, ms) } catch (_: Exception) {}
    }

    private fun stamp() = "zoro-" + SimpleDateFormat("yyyyMMdd-HHmmss", Locale.US).format(Date())

    private fun shoot() = if (mode == "video") record() else photo()

    private fun photo() {
        val ic = imageCapture ?: return done(false, "camera not ready")
        val name = stamp() + ".jpg"
        val opts = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
            val values = ContentValues().apply {
                put(MediaStore.MediaColumns.DISPLAY_NAME, name)
                put(MediaStore.MediaColumns.MIME_TYPE, "image/jpeg")
                put(MediaStore.MediaColumns.RELATIVE_PATH, "Pictures/Zoro")
            }
            ImageCapture.OutputFileOptions.Builder(contentResolver,
                MediaStore.Images.Media.EXTERNAL_CONTENT_URI, values).build()
        } else {
            ImageCapture.OutputFileOptions.Builder(outFile(Environment.DIRECTORY_PICTURES, name)).build()
        }
        countText.text = ""
        beep(250)
        ic.takePicture(opts, ContextCompat.getMainExecutor(this), object : ImageCapture.OnImageSavedCallback {
            override fun onImageSaved(output: ImageCapture.OutputFileResults) {
                countText.text = "Saved"
                main.postDelayed({ done(true, "Took a photo; saved to Pictures/Zoro/$name") }, 600)
            }
            override fun onError(e: ImageCaptureException) {
                done(false, "the photo failed: ${e.message}")
            }
        })
    }

    @SuppressLint("MissingPermission")    // RECORD_AUDIO is checked right here
    private fun record() {
        val vc = videoCapture ?: return done(false, "camera not ready")
        val name = stamp() + ".mp4"
        val pending: PendingRecording = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
            val values = ContentValues().apply {
                put(MediaStore.MediaColumns.DISPLAY_NAME, name)
                put(MediaStore.MediaColumns.MIME_TYPE, "video/mp4")
                put(MediaStore.MediaColumns.RELATIVE_PATH, "Movies/Zoro")
            }
            vc.output.prepareRecording(this, MediaStoreOutputOptions.Builder(contentResolver,
                MediaStore.Video.Media.EXTERNAL_CONTENT_URI).setContentValues(values).build())
        } else {
            vc.output.prepareRecording(this,
                FileOutputOptions.Builder(outFile(Environment.DIRECTORY_MOVIES, name)).build())
        }
        val withAudio = if (granted(Manifest.permission.RECORD_AUDIO)) pending.withAudioEnabled() else pending
        beep(250)
        countText.textSize = 22f
        countText.setTextColor(Color.rgb(255, 90, 90))
        countText.gravity = Gravity.TOP or Gravity.END
        countText.setPadding(0, dp(40), dp(20), 0)
        recording = withAudio.start(ContextCompat.getMainExecutor(this)) { ev ->
            if (ev is VideoRecordEvent.Finalize) {
                if (finished) return@start
                if (ev.hasError()) done(false, "the video failed (error ${ev.error})")
                else done(true, "Recorded a $durationS-second video; saved to Movies/Zoro/$name")
            }
        }
        tick(durationS)
    }

    private fun tick(left: Int) {
        if (finished) return
        if (left <= 0) {
            countText.text = "Saving…"
            recording?.stop()
            return
        }
        countText.text = "● REC ${left}s"
        main.postDelayed({ tick(left - 1) }, 1000)
    }

    private fun outFile(dir: String, name: String): File {
        val folder = File(getExternalFilesDir(dir), "Zoro").apply { mkdirs() }
        return File(folder, name)
    }

    private fun cancel() {
        if (finished) return
        done(false, "cancelled by the user")
    }

    private fun done(ok: Boolean, message: String) {
        if (finished) return
        finished = true
        main.removeCallbacksAndMessages(null)
        try { recording?.stop() } catch (_: Exception) {}
        recording = null
        val res = JSONObject().put("ok", ok)
        if (ok) res.put("text", message) else res.put("error", message)
        pending[requestId]?.complete(res)
        finish()
    }

    override fun onStop() {
        super.onStop()
        // Left the screen (home / another app): never keep the camera open in the background.
        if (!isChangingConfigurations && !askingPermission) done(false, "the camera screen was closed")
    }

    override fun onDestroy() {
        if (!finished) done(false, "the camera screen was closed")
        tones?.release()
        super.onDestroy()
    }

    companion object {
        private const val TAG = "ZoroCamera"
        private const val EXTRA_ID = "id"
        private const val EXTRA_MODE = "mode"
        private const val EXTRA_DELAY = "delay_s"
        private const val EXTRA_DURATION = "duration_s"
        private const val EXTRA_FACING = "camera"
        private val pending = ConcurrentHashMap<String, CompletableFuture<JSONObject>>()

        /** The tool the server may call (same contract as the desktop's camera.capture). */
        val SPEC: JSONObject
            get() = JSONObject()
                .put("name", "camera.capture")
                .put("description", "Take a photo or record a video with this phone's camera, " +
                    "after a visible countdown (the user sees the preview). Only when the user " +
                    "asks for a photo/selfie/video. camera: back (default) or front (selfies).")
                .put("input_schema", JSONObject()
                    .put("type", "object")
                    .put("properties", JSONObject()
                        .put("mode", JSONObject().put("type", "string").put("enum", JSONArray(listOf("photo", "video"))))
                        .put("delay_s", JSONObject().put("type", "integer").put("minimum", 0).put("maximum", 30))
                        .put("duration_s", JSONObject().put("type", "integer").put("minimum", 1).put("maximum", 60))
                        .put("camera", JSONObject().put("type", "string").put("enum", JSONArray(listOf("front", "back")))))
                    .put("required", JSONArray(listOf("mode")))
                    .put("additionalProperties", false))
                .put("read_only", false)

        /** Blocking (call off the main thread): open the capture screen, wait for the result. */
        fun capture(ctx: Context, args: JSONObject): JSONObject {
            val km = ctx.getSystemService(Context.KEYGUARD_SERVICE) as KeyguardManager
            if (km.isKeyguardLocked) {
                return JSONObject().put("ok", false).put("error", "the phone is locked — unlock it first")
            }
            val mode = if (args.optString("mode") == "video") "video" else "photo"
            val delay = args.optInt("delay_s", 3).coerceIn(0, 30)
            val duration = args.optInt("duration_s", 10).coerceIn(1, 60)
            val id = UUID.randomUUID().toString()
            val fut = CompletableFuture<JSONObject>()
            pending[id] = fut
            try {
                ctx.startActivity(Intent(ctx, CameraCaptureActivity::class.java)
                    .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_NO_ANIMATION)
                    .putExtra(EXTRA_ID, id).putExtra(EXTRA_MODE, mode)
                    .putExtra(EXTRA_DELAY, delay).putExtra(EXTRA_DURATION, duration)
                    // The back camera unless a selfie / the front one was asked for (like the camera app).
                    .putExtra(EXTRA_FACING, if (args.optString("camera") == "front") "front" else "back"))
                val waitS = delay + (if (mode == "video") duration else 0) + 60L
                return fut.get(waitS, TimeUnit.SECONDS)
            } catch (e: TimeoutException) {
                return JSONObject().put("ok", false).put("error", "the camera didn't respond")
            } catch (e: Exception) {
                return JSONObject().put("ok", false).put("error", "could not open the camera: ${e.message}")
            } finally {
                pending.remove(id)
            }
        }
    }
}
