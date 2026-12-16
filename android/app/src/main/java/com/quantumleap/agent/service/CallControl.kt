package com.quantumleap.agent.service

import android.Manifest
import android.accessibilityservice.AccessibilityService
import android.annotation.SuppressLint
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.net.Uri
import android.os.Build
import android.provider.ContactsContract.CommonDataKinds.Phone
import android.telecom.TelecomManager
import android.view.accessibility.AccessibilityNodeInfo
import androidx.core.content.ContextCompat
import com.quantumleap.agent.ui.PermissionRequestActivity
import org.json.JSONArray
import org.json.JSONObject

/**
 * Phone calls by voice, all with Android's own call stack:
 *   answer  - pick up the ringing call            (TelecomManager.acceptRingingCall)
 *   end     - hang up / reject                     (TelecomManager.endCall)
 *   call    - call a contact or number             (ACTION_CALL)
 *   add     - conference: call another contact (the current call goes on hold), wait
 *             for them to pick up, then tap the dialer's Merge button
 *   merge   - tap Merge now
 * Contacts are looked up HERE; numbers never go to the server.
 */
object CallControl {
    private val PERMS = arrayOf(Manifest.permission.CALL_PHONE, Manifest.permission.ANSWER_PHONE_CALLS,
        Manifest.permission.READ_CONTACTS, Manifest.permission.READ_PHONE_STATE)

    val SPEC: JSONObject
        get() = JSONObject()
            .put("name", "phone.call")
            .put("description", "Phone calls on this phone: action answer (pick up the ringing " +
                "call), end (hang up / reject), call (call `name` — a contact name or number), " +
                "add (add `name` to the current call as a conference), merge (merge held calls). " +
                "Only when the user asks.")
            .put("input_schema", JSONObject().put("type", "object")
                .put("properties", JSONObject()
                    .put("action", JSONObject().put("type", "string")
                        .put("enum", JSONArray(listOf("answer", "end", "call", "add", "merge"))))
                    .put("name", JSONObject().put("type", "string"))
                    .put("only_in_call", JSONObject().put("type", "boolean")))
                .put("required", JSONArray(listOf("action")))
                .put("additionalProperties", false))
            .put("read_only", false)

    private fun fail(msg: String) = JSONObject().put("ok", false).put("error", msg)
    private fun ok(msg: String) = JSONObject().put("ok", true).put("text", msg)

    private fun missing(ctx: Context): List<String> = PERMS.filter {
        ContextCompat.checkSelfPermission(ctx, it) != PackageManager.PERMISSION_GRANTED }

    @SuppressLint("MissingPermission")
    fun run(service: AccessibilityService, args: JSONObject): JSONObject {
        val need = missing(service)
        if (need.isNotEmpty()) {
            // The user grants these themselves, on a normal Android prompt.
            PermissionRequestActivity.open(service, need.toTypedArray())
            return fail("Zoro needs your OK to make and answer calls and read your contacts — " +
                "I've opened the prompt on your phone. Allow it, then ask me again.")
        }
        val telecom = service.getSystemService(Context.TELECOM_SERVICE) as TelecomManager
        val action = args.optString("action")
        val name = args.optString("name").trim()
        val inCall = try { telecom.isInCall } catch (e: Exception) { false }
        if (args.optBoolean("only_in_call") && !inCall)
            return fail("not_in_call")
        return when (action) {
            "answer" -> {
                if (!inCall) return fail("your phone isn't ringing")
                @Suppress("DEPRECATION") telecom.acceptRingingCall()
                ok("Answered the call.")
            }
            "end" -> {
                if (!inCall) return fail("there's no call to end")
                if (Build.VERSION.SDK_INT < Build.VERSION_CODES.P) return fail("ending calls needs Android 9+")
                @Suppress("DEPRECATION")
                if (telecom.endCall()) ok("Ended the call.") else fail("Android didn't end the call")
            }
            "call" -> {
                val who = resolve(service, name)
                if (who.has("error")) return who
                dial(service, who.getString("number"))
                ok("Calling ${who.getString("name")}.")
            }
            "add" -> {
                if (!inCall) return fail("you're not on a call — say \"call $name\" to call them")
                val who = resolve(service, name)
                if (who.has("error")) return who
                dial(service, who.getString("number"))
                // Merge is only possible once they pick up: wait for an enabled Merge button.
                val deadline = System.currentTimeMillis() + 60_000
                Thread.sleep(3_000)
                while (System.currentTimeMillis() < deadline) {
                    val merge = findMerge(service)
                    if (merge != null && click(merge)) {
                        return ok("Added ${who.getString("name")} — the calls are merged into a conference.")
                    }
                    Thread.sleep(700)
                }
                ok("Calling ${who.getString("name")} — they haven't picked up yet, or your " +
                    "phone has no Merge button. Tap Merge on the call screen once they answer.")
            }
            "merge" -> {
                val merge = findMerge(service) ?: return fail("there's no Merge button on the call screen right now")
                if (click(merge)) ok("Merged the calls.") else fail("couldn't tap Merge")
            }
            else -> fail("unknown call action $action")
        }
    }

    private fun dial(ctx: Context, number: String) {
        ctx.startActivity(Intent(Intent.ACTION_CALL, Uri.fromParts("tel", number, null))
            .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK))
    }

    /** A contact by name (exact, then a unique partial match) or a spoken/typed number. */
    private fun resolve(ctx: Context, name: String): JSONObject {
        if (name.isBlank()) return fail("who should I call?")
        val digits = name.filter { it.isDigit() || it == '+' }
        if (digits.count { it.isDigit() } >= 3 && digits.length >= name.replace(" ", "").length - 1)
            return JSONObject().put("name", name).put("number", digits)
        val rows = mutableListOf<Triple<String, String, Int>>()     // name, number, rank
        ctx.contentResolver.query(Phone.CONTENT_URI,
            arrayOf(Phone.DISPLAY_NAME, Phone.NUMBER, Phone.IS_SUPER_PRIMARY, Phone.TYPE),
            "${Phone.DISPLAY_NAME} LIKE ?", arrayOf("%$name%"), null)?.use { c ->
            while (c.moveToNext()) {
                val n = c.getString(0) ?: continue
                val num = c.getString(1) ?: continue
                val rank = (if (c.getInt(2) != 0) 0 else 2) + (if (c.getInt(3) == Phone.TYPE_MOBILE) 0 else 1)
                rows.add(Triple(n, num, rank))
            }
        }
        if (rows.isEmpty()) return fail("I couldn't find $name in your contacts")
        val want = name.lowercase()
        val names = rows.map { it.first }.distinct()
        val pick = names.firstOrNull { it.lowercase() == want }
            ?: names.filter { n -> n.lowercase().split(" ").any { it == want } }.singleOrNull()
            ?: names.filter { n -> n.lowercase().split(" ").any { it.startsWith(want) } }.singleOrNull()
            ?: names.singleOrNull()
        if (pick == null)
            return fail("which $name? I found ${names.take(5).joinToString(", ")}")
                .put("choices", JSONArray(names.take(5)))
        val best = rows.filter { it.first == pick }.minByOrNull { it.third }!!
        return JSONObject().put("name", pick).put("number", best.second)
    }

    private fun findMerge(service: AccessibilityService): AccessibilityNodeInfo? {
        val roots = try { service.windows.mapNotNull { it.root } } catch (e: Exception) { emptyList() } +
            listOfNotNull(service.rootInActiveWindow)
        for (r in roots) {
            find(r) { n ->
                val t = (n.text ?: n.contentDescription ?: "").toString().trim().lowercase()
                (t == "merge" || t == "merge calls") && n.isEnabled
            }?.let { return it }
        }
        return null
    }

    private fun find(n: AccessibilityNodeInfo?, ok: (AccessibilityNodeInfo) -> Boolean): AccessibilityNodeInfo? {
        if (n == null) return null
        if (ok(n)) return n
        for (i in 0 until n.childCount) find(n.getChild(i), ok)?.let { return it }
        return null
    }

    private fun click(n: AccessibilityNodeInfo): Boolean {
        var cur: AccessibilityNodeInfo? = n
        while (cur != null) {
            if (cur.isClickable && cur.isEnabled) return cur.performAction(AccessibilityNodeInfo.ACTION_CLICK)
            cur = cur.parent
        }
        return false
    }
}
