package com.quantumleap.agent.ui

import android.app.Activity
import android.content.Context
import android.content.Intent
import android.os.Bundle

/** A see-through screen that shows Android's own permission prompt, then closes.
 *  The user decides; Zoro never grants anything itself. */
class PermissionRequestActivity : Activity() {
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        val perms = intent.getStringArrayExtra(EXTRA) ?: emptyArray()
        if (perms.isEmpty()) finish() else requestPermissions(perms, 7)
    }

    override fun onRequestPermissionsResult(code: Int, perms: Array<out String>, res: IntArray) {
        super.onRequestPermissionsResult(code, perms, res)
        finish()
    }

    companion object {
        private const val EXTRA = "perms"
        fun open(ctx: Context, perms: Array<String>) {
            ctx.startActivity(Intent(ctx, PermissionRequestActivity::class.java)
                .putExtra(EXTRA, perms).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK))
        }
    }
}
