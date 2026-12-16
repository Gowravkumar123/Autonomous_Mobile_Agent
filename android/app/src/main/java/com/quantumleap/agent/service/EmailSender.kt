package com.quantumleap.agent.service

import android.accessibilityservice.AccessibilityService
import android.app.KeyguardManager
import android.content.Context
import android.content.Intent
import android.net.Uri
import android.view.accessibility.AccessibilityNodeInfo
import org.json.JSONArray
import org.json.JSONObject

/**
 * "Send": the server only calls this after the user saw the draft and said send.
 * Opens Gmail's compose screen filled in (To / Subject / Body, from the user's own Gmail
 * account) and taps its Send button, then checks the compose screen closed.
 * Not offered to the general agent (the server filters it out) — only the email lane uses it.
 */
object EmailSender {
    private const val GMAIL = "com.google.android.gm"

    val SPEC: JSONObject
        get() = JSONObject()
            .put("name", "email.send")
            .put("description", "Send an email with Gmail on this phone (only after the user " +
                "approved the exact draft).")
            .put("input_schema", JSONObject().put("type", "object")
                .put("properties", JSONObject()
                    .put("to", JSONObject().put("type", "string"))
                    .put("subject", JSONObject().put("type", "string"))
                    .put("body", JSONObject().put("type", "string")))
                .put("required", JSONArray(listOf("to", "subject", "body")))
                .put("additionalProperties", false))
            .put("read_only", false)

    private fun fail(msg: String) = JSONObject().put("ok", false).put("error", msg)

    fun run(service: AccessibilityService, args: JSONObject): JSONObject {
        val to = args.optString("to").trim()
        val subject = args.optString("subject").trim()
        val body = args.optString("body")
        if (!Regex("^[^@\\s]+@[^@\\s]+\\.[^@\\s]+$").matches(to) || subject.isEmpty() || body.isBlank())
            return fail("the email is missing its address, subject or text")
        val km = service.getSystemService(Context.KEYGUARD_SERVICE) as KeyguardManager
        if (km.isKeyguardLocked)
            return fail("your phone is locked — unlock it and ask me to send it again")
        if (service.packageManager.getLaunchIntentForPackage(GMAIL) == null)
            return fail("Gmail isn't installed on your phone")

        val intent = Intent(Intent.ACTION_SENDTO, Uri.parse("mailto:" + Uri.encode(to))).apply {
            setPackage(GMAIL)
            putExtra(Intent.EXTRA_EMAIL, arrayOf(to))
            putExtra(Intent.EXTRA_SUBJECT, subject)
            putExtra(Intent.EXTRA_TEXT, body)
            addFlags(Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_CLEAR_TOP)
        }
        try {
            service.startActivity(intent)
        } catch (e: Exception) {
            return fail("couldn't open Gmail (${e.javaClass.simpleName})")
        }

        // Wait for the compose screen and its Send button.
        var send: AccessibilityNodeInfo? = null
        val deadline = System.currentTimeMillis() + 12_000
        while (System.currentTimeMillis() < deadline) {
            Thread.sleep(400)
            send = findSend(service)
            if (send != null) break
        }
        if (send == null)
            return fail("Gmail's compose screen didn't open — the email wasn't sent")
        Thread.sleep(600)                      // let Gmail finish filling the fields
        send = findSend(service) ?: send
        if (!click(send))
            return fail("couldn't tap Gmail's Send button — the draft is open on your phone")

        // Sent = the compose screen closed (Gmail returns to the inbox / previous app).
        val closeBy = System.currentTimeMillis() + 8_000
        while (System.currentTimeMillis() < closeBy) {
            Thread.sleep(400)
            if (findSend(service) == null)
                return JSONObject().put("ok", true).put("text", "Sent with Gmail to $to.")
        }
        return fail("Gmail didn't confirm sending — please check the email open on your phone")
    }

    private fun findSend(service: AccessibilityService): AccessibilityNodeInfo? {
        val root = service.rootInActiveWindow ?: return null
        if (root.packageName?.toString() != GMAIL) return null
        root.findAccessibilityNodeInfosByViewId("$GMAIL:id/send").firstOrNull()?.let { return it }
        return find(root) { n ->
            val d = n.contentDescription?.toString()?.trim() ?: n.text?.toString()?.trim() ?: ""
            d.equals("Send", ignoreCase = true)
        }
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
            if (cur.isClickable && cur.isEnabled)
                return cur.performAction(AccessibilityNodeInfo.ACTION_CLICK)
            cur = cur.parent
        }
        return false
    }
}
