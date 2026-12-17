package com.quantumleap.agent.service

import android.accessibilityservice.AccessibilityService
import android.accessibilityservice.GestureDescription
import android.content.Intent
import android.graphics.Path
import android.graphics.Rect
import android.os.Bundle
import android.view.accessibility.AccessibilityNodeInfo
import com.quantumleap.agent.model.AgentAction

/**
 * Executes ONE permitted action against the current tree. The policy engine has
 * already cleared anything sensitive on the backend; by the time an `act` reaches
 * here it is a read-only or reversible step. Secrets are never typed by the agent.
 */
class ActionExecutor(private val service: AccessibilityService) {

    /** Why the last execute() failed, for the brain ("" = no particular reason). */
    var lastError: String = ""
        private set

    /** Returns true if the action was dispatched. */
    fun execute(action: AgentAction, nodesByRef: List<AccessibilityNodeInfo>,
                fingerprints: List<TreeSerializer.Fingerprint> = emptyList()): Boolean {
        lastError = ""
        if (action.type == "tap" || action.type == "type") {
            val ref = action.ref
            val n = node(ref, nodesByRef)
            val why = if (n != null && ref != null)
                staleReason(n, fingerprints.getOrNull(ref), ref, names = action.type == "tap")
            else null
            if (why != null) { lastError = why; return false }
        }
        return when (action.type) {
            "tap" -> tap(node(action.ref, nodesByRef))
            "tap_xy" -> tapXY(action.x, action.y)
            "type" -> type(node(action.ref, nodesByRef), action.text ?: "")
            "enter" -> imeEnter(nodesByRef)
            "scroll" -> scroll(action.direction ?: "down", nodesByRef)
            "swipe" -> swipe(action.direction ?: "up")
            "back" -> service.performGlobalAction(AccessibilityService.GLOBAL_ACTION_BACK)
            "home" -> service.performGlobalAction(AccessibilityService.GLOBAL_ACTION_HOME)
            "open_app" -> openApp(action.text)
            "wait" -> true
            else -> false
        }
    }

    private fun node(ref: Int?, nodes: List<AccessibilityNodeInfo>): AccessibilityNodeInfo? =
        ref?.let { nodes.getOrNull(it) }

    /** Tap a point given as fractions (0..1) of the screen — used when the tree has no
     *  element to target but the screenshot shows the control. */
    private fun tapXY(x: Double?, y: Double?): Boolean {
        if (x == null || y == null) return false
        val dm = service.resources.displayMetrics
        val px = (x.coerceIn(0.0, 1.0) * dm.widthPixels).toFloat()
        val py = (y.coerceIn(0.0, 1.0) * dm.heightPixels).toFloat()
        return tapAt(px, py)
    }

    /** Press the keyboard's Go/Search/Enter (IME action) on the focused editable field
     *  — submits a search or form without needing to find a 'Go' button. */
    private fun imeEnter(nodes: List<AccessibilityNodeInfo>): Boolean {
        val target = nodes.firstOrNull { it.isFocused && it.isEditable }
            ?: nodes.firstOrNull { it.isEditable } ?: return false
        if (android.os.Build.VERSION.SDK_INT >= android.os.Build.VERSION_CODES.R) {
            if (target.performAction(
                    AccessibilityNodeInfo.AccessibilityAction.ACTION_IME_ENTER.id)) return true
        }
        // Fallback: a tap gesture on the on-screen keyboard's enter is not reliable,
        // so try the node's default click as a last resort.
        return target.performAction(AccessibilityNodeInfo.ACTION_CLICK)
    }

    private fun tap(node: AccessibilityNodeInfo?): Boolean {
        node ?: return false
        // Prefer the semantic click; fall back to a tap gesture at the node centre.
        if (node.isClickable && node.performAction(AccessibilityNodeInfo.ACTION_CLICK)) return true
        var p: AccessibilityNodeInfo? = node
        while (p != null) {
            if (p.isClickable && p.performAction(AccessibilityNodeInfo.ACTION_CLICK)) return true
            p = p.parent
        }
        val r = Rect().also { node.getBoundsInScreen(it) }
        return tapAt(r.exactCenterX(), r.exactCenterY())
    }

    /**
     * freefall's stale-target check: re-read the node right before acting. null = still
     * the element the model chose; else why not (gone, or now shows something else).
     */
    private fun staleReason(n: AccessibilityNodeInfo, fp: TreeSerializer.Fingerprint?,
                            ref: Int, names: Boolean): String? {
        if (!n.refresh()) return "stale_target: #$ref is no longer on screen — observe again"
        fp ?: return null
        val now = TreeSerializer.fingerprintOf(n)
        if (now.cls != fp.cls || now.id != fp.id)
            return "stale_target: #$ref was replaced by another element — observe again"
        if (names && (now.text != fp.text || now.desc != fp.desc)) {
            val shown = now.text.ifBlank { now.desc }.take(40)
            return "stale_target: #$ref now reads '$shown' — the screen changed; observe again"
        }
        val r = Rect().also { n.getBoundsInScreen(it) }
        if (r.width() <= 0 || r.height() <= 0)
            return "stale_target: #$ref is no longer visible — observe again"
        return null
    }

    private fun type(node: AccessibilityNodeInfo?, text: String): Boolean {
        node ?: return false
        if (node.isPassword) {
            lastError = "refused: the user must type secrets themselves"
            return false
        }
        node.performAction(AccessibilityNodeInfo.ACTION_FOCUS)
        val args = Bundle().apply {
            putCharSequence(AccessibilityNodeInfo.ACTION_ARGUMENT_SET_TEXT_CHARSEQUENCE, text)
        }
        if (!node.performAction(AccessibilityNodeInfo.ACTION_SET_TEXT, args)) return false
        // freefall: verified text replacement — read it back; never retry blindly (a
        // retry can append). Some fields format what they hold, so compare loosely.
        Thread.sleep(120)
        if (node.refresh()) {
            val have = node.text?.toString() ?: ""
            if (!typedOk(text, have)) {
                lastError = "typed text didn't stick: the field now shows '${have.take(60)}'. " +
                    "Observe, then fix it (don't type again blindly)"
                return false
            }
        }
        return true
    }

    private fun typedOk(want: String, have: String): Boolean {
        val squash = { s: String -> s.lowercase().filter { it.isLetterOrDigit() } }
        val w = squash(want)
        return w.isEmpty() || squash(have).contains(w)
    }

    private fun scroll(direction: String, nodes: List<AccessibilityNodeInfo>): Boolean {
        val scrollable = nodes.firstOrNull { it.isScrollable } ?: return false
        val action = if (direction == "up")
            AccessibilityNodeInfo.ACTION_SCROLL_BACKWARD
        else
            AccessibilityNodeInfo.ACTION_SCROLL_FORWARD
        return scrollable.performAction(action)
    }

    private fun tapAt(x: Float, y: Float): Boolean {
        val path = Path().apply { moveTo(x, y) }
        val stroke = GestureDescription.StrokeDescription(path, 0, 60)
        val gesture = GestureDescription.Builder().addStroke(stroke).build()
        return service.dispatchGesture(gesture, null, null)
    }

    private fun swipe(direction: String): Boolean {
        val dm = service.resources.displayMetrics
        val cx = dm.widthPixels / 2f
        val (y1, y2) = if (direction == "up")
            dm.heightPixels * 0.7f to dm.heightPixels * 0.3f
        else
            dm.heightPixels * 0.3f to dm.heightPixels * 0.7f
        val path = Path().apply { moveTo(cx, y1); lineTo(cx, y2) }
        val stroke = GestureDescription.StrokeDescription(path, 0, 300)
        return service.dispatchGesture(GestureDescription.Builder().addStroke(stroke).build(), null, null)
    }

    /**
     * Launch an app given a package id OR a friendly name ("Swiggy"). The name is
     * resolved dynamically against the launcher's visible app labels, so no hardcoded
     * name->package table is needed — it works for any installed app on any device.
     */
    private fun openApp(nameOrPackage: String?): Boolean {
        val query = nameOrPackage?.trim().orEmpty()
        if (query.isEmpty()) return false
        val pm = service.packageManager

        // 1. Exact package id? launch directly.
        pm.getLaunchIntentForPackage(query)?.let {
            it.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
            service.startActivity(it)
            return true
        }

        // 2. Resolve by visible app label.
        val pkg = findPackageByLabel(query) ?: return false
        val intent = pm.getLaunchIntentForPackage(pkg) ?: return false
        intent.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
        service.startActivity(intent)
        return true
    }

    private fun findPackageByLabel(name: String): String? = labelToPackage(service, name)

    companion object {
        /** Package for an app name or package id (installed, launchable), else null. */
        fun packageFor(ctx: android.content.Context, nameOrPackage: String): String? {
            val q = nameOrPackage.trim()
            if (q.isEmpty()) return null
            if (ctx.packageManager.getLaunchIntentForPackage(q) != null) return q
            return labelToPackage(ctx, q)
        }

        private fun labelToPackage(ctx: android.content.Context, name: String): String? {
            val pm = ctx.packageManager
            val q = name.lowercase()
            val launchables = pm.queryIntentActivities(
                Intent(Intent.ACTION_MAIN).addCategory(Intent.CATEGORY_LAUNCHER), 0)
            var partial: String? = null
            for (ri in launchables) {
                val label = ri.loadLabel(pm).toString().lowercase()
                val pkg = ri.activityInfo.packageName
                if (label == q) return pkg                       // exact label match wins
                if (partial == null && (label.contains(q) || q.contains(label))) partial = pkg
            }
            return partial
        }
    }
}
