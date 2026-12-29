package cot.voice

import android.content.Context

class Prefs(context: Context) {
    private val p = context.getSharedPreferences("voice", Context.MODE_PRIVATE)
    val url get() = p.getString("url", "")!!
    val token get() = p.getString("token", "")!!
    var carMic: Boolean
        get() = p.getBoolean("carMic", true)
        set(value) = p.edit().putBoolean("carMic", value).apply()

    /** The latest known, for Android Auto's list before connecting. */
    var projects: List<String>
        get() = p.getString("projects", "")!!.split("\n").filter { it.isNotEmpty() }
        set(value) = p.edit().putString("projects", value.joinToString("\n")).apply()

    /** Takes a code of /voice pair, "wss://…|token"; false if it isn't one. */
    fun pair(code: String): Boolean {
        val (url, token) = code.trim().split("|").takeIf { it.size == 2 } ?: return false
        val secure = url.startsWith("wss://") || BuildConfig.DEBUG && url.startsWith("ws://")
        if (!secure || token.length < 20) return false
        p.edit().putString("url", url.trimEnd('/')).putString("token", token).apply()
        return true
    }
}
