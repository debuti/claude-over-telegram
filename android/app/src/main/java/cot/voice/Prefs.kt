package cot.voice

import android.content.Context

class Prefs(context: Context) {
    private val p = context.getSharedPreferences("voice", Context.MODE_PRIVATE)

    /** What Telegram gives each app to log in with, from my.telegram.org. */
    val apiId get() = p.getInt("apiId", 0)
    val apiHash get() = p.getString("apiHash", "")!!
    fun keys(id: Int, hash: String) = p.edit().putInt("apiId", id).putString("apiHash", hash).apply()

    /** The bot's group, and the topic the app is in. */
    var chat: Long
        get() = p.getLong("chat", 0)
        set(value) = p.edit().putLong("chat", value).apply()
    var topic: Int
        get() = p.getInt("topic", 0)
        set(value) = p.edit().putInt("topic", value).apply()

    var carMic: Boolean
        get() = p.getBoolean("carMic", true)
        set(value) = p.edit().putBoolean("carMic", value).apply()

    /** The latest known, for Android Auto's list before connecting. */
    var projects: List<String>
        get() = p.getString("projects", "")!!.split("\n").filter { it.isNotEmpty() }
        set(value) = p.edit().putString("projects", value.joinToString("\n")).apply()
}
