package com.quantumleap.agent.service

import android.app.SearchManager
import android.content.Context
import android.content.Intent
import android.net.Uri
import android.util.Log
import org.json.JSONArray
import org.json.JSONObject

/**
 * `app.search`: open an app straight onto ITS OWN search results for a query, instead of
 * hunting for the search box (live: on Zepto the box was buried ~250 nodes deep and the
 * agent tapped guessed spots for a minute).
 *
 * Only ever inside the named app (every intent is pinned to its package — never a browser):
 *  1. the app's own web link (App Links), for apps known to handle their search URL;
 *  2. Android's standard search request (ACTION_SEARCH), which some apps answer.
 * If neither is supported the tool says so, and the agent uses the app's search box.
 * Nothing is bought or sent: it only shows search results.
 */
object AppSearch {
    private const val TAG = "AppSearch"

    // Search links of common apps (the app opens them itself when it declares the link).
    // {q} = the URL-encoded query. A wrong/unsupported one is simply skipped.
    private val LINKS: Map<String, List<String>> = mapOf(
        "com.zeptoconsumerapp" to listOf("https://www.zeptonow.com/search?query={q}"),
        "com.grofers.customerapp" to listOf("https://blinkit.com/s/?q={q}"),
        "in.amazon.mShop.android.shopping" to listOf("https://www.amazon.in/s?k={q}"),
        "com.flipkart.android" to listOf("https://www.flipkart.com/search?q={q}"),
        "com.bigbasket.mobileapp" to listOf("https://www.bigbasket.com/ps/?q={q}"),
        "in.swiggy.android" to listOf("https://www.swiggy.com/search?query={q}"),
        "com.google.android.youtube" to listOf("https://www.youtube.com/results?search_query={q}"),
        "com.spotify.music" to listOf("spotify:search:{q}"),
        "com.google.android.apps.maps" to listOf("geo:0,0?q={q}"),
        "com.android.vending" to listOf("market://search?q={q}"),
    )

    val SPEC: JSONObject
        get() = JSONObject()
            .put("name", "app.search")
            .put("description", "Open an app on THIS phone straight onto its own search " +
                "results for a query (e.g. app 'Zepto', query 'milk'). Try this FIRST when a " +
                "task needs searching inside an app; then check the screen shows the results. " +
                "If it says the app has no direct search, use the app's search box instead.")
            .put("input_schema", JSONObject()
                .put("type", "object")
                .put("properties", JSONObject()
                    .put("app", JSONObject().put("type", "string")
                        .put("description", "app name as on the home screen, or its package"))
                    .put("query", JSONObject().put("type", "string")))
                .put("required", JSONArray(listOf("app", "query")))
                .put("additionalProperties", false))

    fun run(ctx: Context, args: JSONObject): JSONObject {
        val app = args.optString("app").trim()
        val query = args.optString("query").trim().take(200)
        if (app.isEmpty() || query.isEmpty()) return fail("give both app and query")
        val pkg = ActionExecutor.packageFor(ctx, app) ?: return fail("'$app' isn't installed")
        val pm = ctx.packageManager
        val label = runCatching { pm.getApplicationLabel(pm.getApplicationInfo(pkg, 0)).toString() }
            .getOrDefault(app)
        val q = Uri.encode(query)
        val tries = mutableListOf<Pair<String, Intent>>()
        LINKS[pkg].orEmpty().forEach { t ->
            tries += "its search link" to Intent(Intent.ACTION_VIEW, Uri.parse(t.replace("{q}", q)))
        }
        tries += "Android search" to Intent(Intent.ACTION_SEARCH).putExtra(SearchManager.QUERY, query)
        for ((how, intent) in tries) {
            intent.setPackage(pkg).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_CLEAR_TOP)
            if (intent.resolveActivity(pm) == null) continue
            try {
                ctx.startActivity(intent)
                Log.i(TAG, "$pkg: search via $how")
                return JSONObject().put("ok", true).put("text",
                    "Opened $label's search for \"$query\" (via $how). Look at the screen: " +
                        "if results for \"$query\" aren't showing, use the app's search box.")
            } catch (e: Exception) {
                Log.i(TAG, "$pkg: $how failed: ${e.message}")
            }
        }
        return fail("$label has no direct search link — open it and use its search box")
    }

    private fun fail(msg: String) = JSONObject().put("ok", false).put("error", msg)
}
