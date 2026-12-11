package com.quantumleap.agent.net

import android.content.Context
import com.quantumleap.agent.BuildConfig
import com.quantumleap.agent.net.Auth.withAuth
import okhttp3.Call
import okhttp3.Callback
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import okhttp3.Response
import org.json.JSONObject
import java.io.IOException
import java.util.concurrent.TimeUnit

/**
 * The phone's calls to the server, shared by the app screen and the background service.
 *
 * Everything the user says or types goes into ONE conversation (the same session the
 * hands-free voice uses): the server's conversational brain decides — answer directly,
 * start a task, correct / steer the running one, change the volume, answer a question —
 * exactly like the desktop app.
 */
object ZoroApi {
    // Turns can take a while (the brain may answer from a web search).
    private val http = OkHttpClient.Builder()
        .connectTimeout(15, TimeUnit.SECONDS)
        .readTimeout(90, TimeUnit.SECONDS)
        .retryOnConnectionFailure(true)
        .build()
    private val JSON = "application/json".toMediaType()

    /** One ongoing conversation per phone (typed and spoken turns share it). */
    fun sessionId(ctx: Context): String {
        val prefs = ctx.getSharedPreferences("agent", Context.MODE_PRIVATE)
        return prefs.getString("voice_sid", null) ?: ("zoro-" + java.util.UUID.randomUUID()
            .toString().take(12)).also { prefs.edit().putString("voice_sid", it).apply() }
    }

    /** Result of a conversation turn. */
    data class Turn(val reply: String, val taskId: String, val intent: String)

    /**
     * Say/type something to Zoro. [done] runs on a worker thread with the brain's reply, or
     * an error message (null turn). An older server without conversations: starts a task.
     */
    fun turn(ctx: Context, text: String, done: (Turn?, String?) -> Unit) {
        val body = JSONObject().put("text", text.take(2000)).put("device_id", Auth.deviceId)
        post(ctx, "/v1/voice/${sessionId(ctx)}/turns", body) { code, json, err ->
            when {
                err != null -> done(null, err)
                code == 401 || code == 403 -> done(null, "signed out")
                code == 404 || code == 405 -> startTask(ctx, text, done)
                code !in 200..299 -> done(null, detail(json) ?: "server error $code")
                else -> done(Turn(json?.optString("reply").orEmpty(),
                                  json?.optString("task_id").orEmpty(),
                                  json?.optString("intent").orEmpty()), null)
            }
        }
    }

    private fun startTask(ctx: Context, text: String, done: (Turn?, String?) -> Unit) {
        post(ctx, "/tasks", JSONObject().put("prompt", text)) { code, json, err ->
            if (err != null || code !in 200..299) done(null, err ?: "server error $code")
            else done(Turn("On it.", json?.optString("task_id").orEmpty(), "new_task"), null)
        }
    }

    /** Upload a document (PDF / Word / text) for a task on the PC. [done]: (id, error). */
    fun upload(ctx: Context, name: String, bytes: ByteArray, done: (String?, String?) -> Unit) {
        val body = okhttp3.MultipartBody.Builder().setType(okhttp3.MultipartBody.FORM)
            .addFormDataPart("file", name,
                bytes.toRequestBody("application/octet-stream".toMediaType()))
            .build()
        val req = Request.Builder().url("${Auth.httpUrl(ctx)}/v1/files").withAuth(ctx)
            .post(body).build()
        http.newCall(req).enqueue(object : Callback {
            override fun onFailure(call: Call, e: IOException) = done(null, e.message ?: "network error")
            override fun onResponse(call: Call, response: Response) {
                val text = response.body?.string().orEmpty(); val code = response.code
                response.close()
                val json = runCatching { JSONObject(text) }.getOrNull()
                if (code in 200..299 && json != null) done(json.optString("id"), null)
                else done(null, detail(json) ?: "upload failed ($code)")
            }
        })
    }

    /** Start a task on the user's PC with attached documents (ids from [upload]). */
    fun startOnPc(ctx: Context, prompt: String, files: List<String>, done: (String?, String?) -> Unit) {
        val body = JSONObject().put("prompt", prompt).put("target", "desktop")
            .put("files", org.json.JSONArray(files))
        post(ctx, "/v1/tasks", body) { code, json, err ->
            when {
                err != null -> done(null, err)
                code !in 200..299 -> done(null, detail(json) ?: "server error $code")
                else -> done(json?.optString("task_id"), null)
            }
        }
    }

    /** Stop everything this phone started (also the kill switch for running tasks). */
    fun stop(ctx: Context, done: (Boolean) -> Unit = {}) {
        post(ctx, "/stop", JSONObject()) { code, _, err -> done(err == null && code in 200..299) }
    }

    /** Fetch one task (prompt, goal, state, summary). */
    fun task(ctx: Context, id: String, done: (JSONObject?) -> Unit) {
        val req = Request.Builder().url("${Auth.httpUrl(ctx)}/v1/tasks/$id")
            .withAuth(ctx).get().build()
        http.newCall(req).enqueue(object : Callback {
            override fun onFailure(call: Call, e: IOException) = done(null)
            override fun onResponse(call: Call, response: Response) {
                val text = response.body?.string().orEmpty()
                val ok = response.isSuccessful
                response.close()
                done(if (ok) runCatching { JSONObject(text) }.getOrNull() else null)
            }
        })
    }

    /** Owner sign-in: username + password -> this phone's session token (password not kept). */
    fun login(ctx: Context, username: String, password: String, done: (Boolean, String) -> Unit) {
        val body = JSONObject().put("username", username.trim()).put("password", password)
            .put("device_id", Auth.deviceId)
        post(ctx, "/v1/auth/login", body, auth = false) { code, json, err ->
            when {
                err != null -> done(false, "Couldn't reach the server: $err")
                code == 200 && !json?.optString("token").isNullOrBlank() -> {
                    Auth.save(ctx, json!!.optString("token"))
                    Auth.saveUser(ctx, username.trim())
                    done(true, "Signed in")
                }
                code == 429 -> done(false, "Too many attempts — wait a few minutes")
                code == 503 -> done(false, "Sign-in isn't set up on the server yet")
                else -> done(false, detail(json) ?: "Wrong username or password")
            }
        }
    }

    /** Sign out: the server revokes this phone's token, then it's forgotten here. */
    fun logout(ctx: Context, done: () -> Unit) {
        post(ctx, "/v1/auth/logout", JSONObject()) { _, _, _ ->
            Auth.clear(ctx)
            done()
        }
    }

    // ---- "Only my voice": prints are kept per device (each mic sounds different) ----
    /** (samples from this phone, samples on the whole account); null if unreachable. */
    fun voiceprintClips(ctx: Context, done: (Pair<Int, Int>?) -> Unit) {
        val req = Request.Builder().url("${Auth.httpUrl(ctx)}/v1/voice/voiceprint")
            .withAuth(ctx).get().build()
        http.newCall(req).enqueue(object : Callback {
            override fun onFailure(call: Call, e: IOException) = done(null)
            override fun onResponse(call: Call, response: Response) {
                val t = response.body?.string().orEmpty(); val ok = response.isSuccessful
                response.close()
                done(if (ok) runCatching { JSONObject(t).let {
                    val n = it.optInt("clips"); n to it.optInt("total", n) } }.getOrNull() else null)
            }
        })
    }

    /** Add one sample (16 kHz mono PCM16, a few seconds). Only the voiceprint numbers are
     *  kept on the server — never the audio. */
    fun voiceprintAdd(ctx: Context, pcm: ByteArray, done: (Int?, String?) -> Unit) {
        val b64 = android.util.Base64.encodeToString(pcm, android.util.Base64.NO_WRAP)
        post(ctx, "/v1/voice/voiceprint", JSONObject().put("pcm_b64", b64)) { code, json, err ->
            if (err != null || code !in 200..299) done(null, err ?: detail(json) ?: "server error $code")
            else done(json?.optInt("clips"), null)
        }
    }

    fun voiceprintClear(ctx: Context, done: (Boolean) -> Unit) {
        val req = Request.Builder().url("${Auth.httpUrl(ctx)}/v1/voice/voiceprint")
            .withAuth(ctx).delete().build()
        http.newCall(req).enqueue(object : Callback {
            override fun onFailure(call: Call, e: IOException) = done(false)
            override fun onResponse(call: Call, response: Response) {
                val ok = response.isSuccessful; response.close(); done(ok)
            }
        })
    }

    private fun detail(json: JSONObject?): String? =
        json?.optString("detail")?.takeIf { it.isNotBlank() }

    private fun post(ctx: Context, path: String, body: JSONObject, auth: Boolean = true,
                     done: (Int, JSONObject?, String?) -> Unit) {
        val b = Request.Builder().url("${Auth.httpUrl(ctx)}$path")
            .post(body.toString().toRequestBody(JSON))
        val req = (if (auth) b.withAuth(ctx) else b).build()
        http.newCall(req).enqueue(object : Callback {
            override fun onFailure(call: Call, e: IOException) =
                done(0, null, e.message ?: "network error")
            override fun onResponse(call: Call, response: Response) {
                val text = response.body?.string().orEmpty()
                val code = response.code
                response.close()
                done(code, runCatching { JSONObject(text) }.getOrNull(), null)
            }
        })
    }
}
