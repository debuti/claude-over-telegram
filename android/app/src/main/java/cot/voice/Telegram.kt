package cot.voice

import android.annotation.SuppressLint
import android.content.Context
import android.os.Build
import android.os.Handler
import android.os.Looper
import android.util.Log
import org.drinkless.tdlib.JsonClient
import org.json.JSONArray
import org.json.JSONObject
import java.io.File
import kotlin.concurrent.thread

/** TDLib, Telegram's own library, as JSON in and out. */
interface Backend {
    fun open()
    fun send(request: String)
    /** The next thing it has to say; null if there was none for a while. */
    fun receive(): String?
}

private class Tdlib : Backend {
    private var client = 0
    override fun open() {
        JsonClient.execute("""{"@type":"setLogVerbosityLevel","new_verbosity_level":1}""")
        client = JsonClient.createClientId()
    }
    override fun send(request: String) = JsonClient.send(client, request)
    override fun receive(): String? = JsonClient.receive(5.0)
}

/**
 * The user's own Telegram account, through which the app talks to the bot: it sends voice messages
 * to a project's topic and gets the bot's. The bot's side is cot/voice.py, with the same captions.
 *
 * There is one per process and it stays until the process ends, as TDLib takes one user of its
 * files at a time. Everything here runs on the main thread. The account's other chats reach TDLib
 * too; nothing here looks at them beyond their names, to pick the group.
 */
@SuppressLint("StaticFieldLeak") // the application's context
object Telegram {
    enum class Step { STARTING, API_ID, API_HASH, PHONE, CODE, PASSWORD, GROUP, READY, UNKNOWN }

    interface Events {
        fun changed()
        /** The bot says something in a topic; [file] is there to be played. */
        fun voice(topic: Int, id: Long, file: String, caption: String)
        fun heard(topic: Int, text: String)
        fun sent(ok: Boolean)
    }

    const val MARK = "🚗"
    const val UNSURE = "$MARK?"
    const val QUIET = "$MARK💤"
    const val HERE = "$MARK→"
    const val HUSHED = "$MARK💤"
    private const val HEARD = "🎙 "
    private const val RECENT = 3600 // seconds an answer nobody listened to is still worth saying

    private val main = Handler(Looper.getMainLooper())
    private lateinit var context: Context
    private lateinit var prefs: Prefs
    private lateinit var backend: Backend
    private var started = false
    private var asked = 0L
    private val waiting = HashMap<Long, (JSONObject) -> Unit>()
    private var apiId = 0
    private val forums = HashSet<Long>() // supergroups with topics
    private val chats = LinkedHashMap<Long, Pair<Long, String>>() // chat: its supergroup and title
    private val unsent = HashMap<Long, File>()
    private val seen = HashSet<Long>()

    var step = Step.STARTING
        private set
    var online = false
        private set
    /** Topic: project name. The latest active first. */
    var topics = linkedMapOf<Int, String>()
        private set
    val working = HashSet<Int>() // topics where the bot is "typing"
    val listeners = LinkedHashSet<Events>()

    fun start(app: Context, with: Backend? = null) {
        if (started) return
        started = true
        context = app.applicationContext
        prefs = Prefs(context)
        backend = with ?: Tdlib()
        open()
        thread(name = "telegram", isDaemon = true) {
            while (true) {
                val text = backend.receive() ?: continue
                val msg = JSONObject(text)
                main.post { take(msg) }
            }
        }
    }

    private fun open() {
        backend.open()
        ask("getOption") { put("name", "version") } // it starts with the first request
    }

    private fun ask(type: String, fill: JSONObject.() -> Unit = {}, then: ((JSONObject) -> Unit)? = null) {
        val request = JSONObject().put("@type", type).apply(fill)
        if (then != null) {
            waiting[++asked] = then
            request.put("@extra", asked)
        }
        backend.send(request.toString())
    }

    private fun ask(type: String, fill: JSONObject.() -> Unit) = ask(type, fill, null)

    private val JSONObject.type get() = getString("@type")
    private val JSONObject.failed get() = type == "error"

    private fun changed() = listeners.toList().forEach { it.changed() }

    private fun take(msg: JSONObject) {
        if (msg.has("@extra")) {
            waiting.remove(msg.getLong("@extra"))?.invoke(msg)
            return
        }
        when (msg.type) {
            "updateAuthorizationState" -> authorize(msg.getJSONObject("authorization_state").type)
            "updateConnectionState" -> {
                val now = msg.getJSONObject("state").type in setOf("connectionStateReady", "connectionStateUpdating")
                if (now == online) return
                online = now
                if (now && step == Step.READY) catchUp(prefs.topic)
                changed()
            }
            "updateSupergroup" -> msg.getJSONObject("supergroup").let {
                if (it.optBoolean("is_forum")) forums.add(it.getLong("id")) else forums.remove(it.getLong("id"))
            }
            "updateNewChat" -> msg.getJSONObject("chat").let {
                val group = it.getJSONObject("type").optLong("supergroup_id")
                if (group != 0L) chats[it.getLong("id")] = group to it.getString("title")
                if (step == Step.GROUP) changed()
            }
            "updateNewMessage" -> news(msg.getJSONObject("message"))
            "updateMessageSendSucceeded" -> sent(msg, true)
            "updateMessageSendFailed" -> {
                Log.w("cot", "not sent: " + msg.optJSONObject("error")?.optString("message"))
                sent(msg, false)
            }
            "updateForumTopicInfo" -> msg.getJSONObject("info").let {
                val id = it.getInt("forum_topic_id")
                if (it.getLong("chat_id") != prefs.chat) return
                if (it.optBoolean("is_closed")) topics.remove(id) else topics[id] = name(it.getString("name"))
                prefs.projects = topics.values.toList()
                changed()
            }
            "updateChatAction" -> {
                if (msg.getLong("chat_id") != prefs.chat) return
                val topic = topic(msg)
                val typing = msg.getJSONObject("action").type == "chatActionTyping"
                if (if (typing) working.add(topic) else working.remove(topic)) changed()
            }
        }
    }

    // --- logging in ----------------------------------------------------------------------

    private fun authorize(state: String) {
        step = when (state) {
            "authorizationStateWaitTdlibParameters" -> if (prefs.apiHash.isEmpty()) Step.API_ID else {
                parameters(prefs.apiId, prefs.apiHash) {}
                Step.STARTING
            }
            "authorizationStateWaitPhoneNumber" -> Step.PHONE
            "authorizationStateWaitCode" -> Step.CODE
            "authorizationStateWaitPassword" -> Step.PASSWORD
            "authorizationStateReady" -> if (prefs.chat == 0L) Step.GROUP.also { chatList() } else {
                enter()
                Step.READY
            }
            "authorizationStateClosed" -> { // logged out: from the beginning
                online = false
                topics.clear(); chats.clear(); forums.clear(); waiting.clear(); working.clear()
                open()
                Step.STARTING
            }
            "authorizationStateLoggingOut", "authorizationStateClosing" -> Step.STARTING
            else -> Step.UNKNOWN.also { Log.w("cot", "can't log in: $state") }
        }
        changed()
    }

    private fun parameters(id: Int, hash: String, then: (JSONObject) -> Unit) = ask("setTdlibParameters", {
        put("database_directory", File(context.noBackupFilesDir, "td").path)
        put("files_directory", File(context.cacheDir, "td").path)
        put("use_chat_info_database", true)
        put("api_id", id)
        put("api_hash", hash)
        put("system_language_code", "en")
        put("device_model", Build.MODEL)
        put("application_version", BuildConfig.VERSION_NAME)
    }, then)

    /** What the user typed for the current step; [wrong] gets Telegram's complaint. */
    fun answer(text: String, wrong: (String) -> Unit) {
        val said = text.trim()
        val then = { result: JSONObject -> if (result.failed) wrong(result.optString("message")) }
        when (step) {
            Step.API_ID -> {
                apiId = said.toIntOrNull() ?: return wrong("api_id: 1234567")
                step = Step.API_HASH
                changed()
            }
            Step.API_HASH -> parameters(apiId, said) { result ->
                if (result.failed) {
                    step = Step.API_ID
                    changed()
                } else prefs.keys(apiId, said)
                then(result)
            }
            Step.PHONE -> ask("setAuthenticationPhoneNumber", { put("phone_number", said) }) { result ->
                then(result)
                // Mistyped keys only show here, and TDLib takes others only from the start.
                if (result.optString("message").contains("API_ID")) {
                    prefs.keys(0, "")
                    ask("close") {}
                }
            }
            Step.CODE -> ask("checkAuthenticationCode", { put("code", said) }, then)
            Step.PASSWORD -> ask("checkAuthenticationPassword", { put("password", text) }, then)
            else -> {}
        }
    }

    fun logOut() {
        prefs.chat = 0
        prefs.topic = 0
        prefs.projects = emptyList()
        ask("logOut") {}
    }

    private fun chatList(then: () -> Unit = {}) {
        ask("loadChats", { put("limit", 100) }) { if (it.failed) then() else chatList(then) }
    }

    /** The groups with topics, by their id: one of them is the bot's. */
    fun groups(): Map<Long, String> = chats.filterValues { it.first in forums }.mapValues { it.value.second }

    fun choose(group: Long) {
        prefs.chat = group
        prefs.topic = 0
        step = Step.READY
        enter()
        changed()
    }

    // --- the bot's group -------------------------------------------------------------------

    private fun enter() = ask("getChat", { put("chat_id", prefs.chat) }) { chat ->
        if (chat.failed) chatList { opened() } else opened() // it only knows those it has loaded
    }

    private fun opened() {
        ask("openChat") { put("chat_id", prefs.chat) } // or it may leave out some of its messages
        ask("getForumTopics", { put("chat_id", prefs.chat).put("limit", 100) }) { found ->
            if (found.failed) {
                Log.w("cot", "no topics: " + found.optString("message"))
                return@ask
            }
            val all = found.getJSONArray("topics").objects().map { it.getJSONObject("info") }
                .filter { !it.optBoolean("is_closed") }.sortedBy { it.optBoolean("is_general") }
            topics = all.associateTo(LinkedHashMap()) { it.getInt("forum_topic_id") to name(it.getString("name")) }
            prefs.projects = topics.values.toList()
            if (prefs.topic !in topics) prefs.topic = topics.keys.firstOrNull() ?: 0
            catchUp(prefs.topic)
            changed()
        }
    }

    private fun JSONArray.objects() = List(length()) { getJSONObject(it) }

    /** A topic's name without the status the bot puts around it ("💤·>60m·name·🧐"). */
    fun name(title: String): String {
        val fields = title.split("·").filter { f -> f.count { it.isLetter() } > 1 }
        return fields.joinToString("·").trim { !it.isLetterOrDigit() }.ifEmpty { title }
    }

    private fun topic(holder: JSONObject) = holder.optJSONObject("topic_id")?.optInt("forum_topic_id") ?: 0

    /** What the bot said in a topic while nobody was there to listen. */
    fun catchUp(topic: Int) {
        if (topic == 0) return
        ask("getForumTopicHistory", {
            put("chat_id", prefs.chat).put("forum_topic_id", topic).put("limit", 50)
        }) { found ->
            if (found.failed) return@ask
            val since = System.currentTimeMillis() / 1000 - RECENT
            found.getJSONArray("messages").objects().reversed().forEach {
                val content = it.getJSONObject("content")
                if (it.getLong("date") > since && content.type == "messageVoiceNote" && !content.optBoolean("is_listened")) {
                    news(it)
                }
            }
        }
    }

    private fun news(message: JSONObject) {
        if (message.getLong("chat_id") != prefs.chat || message.optBoolean("is_outgoing")) return
        val content = message.getJSONObject("content")
        val topic = topic(message)
        val id = message.getLong("id")
        when (content.type) {
            "messageText" -> {
                val text = content.getJSONObject("text").getString("text")
                if (text.startsWith(HEARD)) listeners.toList().forEach { it.heard(topic, text) }
            }
            "messageVoiceNote" -> {
                val caption = content.optJSONObject("caption")?.optString("text").orEmpty()
                // One of another topic waits there until the app goes to it, unless it takes it there.
                if (!caption.startsWith(MARK) || listeners.isEmpty()) return
                if (topic != prefs.topic && caption != HERE) return
                if (!seen.add(id)) return
                if (caption == HERE) prefs.topic = topic
                val file = content.getJSONObject("voice_note").getJSONObject("voice").getInt("id")
                fetch(file, 3) { path ->
                    if (path == null) seen.remove(id) // the next catching up tries again
                    else listeners.toList().forEach { it.voice(topic, id, path, caption) }
                }
            }
        }
    }

    private fun fetch(file: Int, tries: Int, then: (String?) -> Unit): Unit = ask("downloadFile", {
        put("file_id", file).put("priority", 32).put("synchronous", true)
    }) { got ->
        val path = got.optJSONObject("local")?.takeIf { it.optBoolean("is_downloading_completed") }?.optString("path")
        when {
            path != null -> then(path)
            tries > 1 -> main.postDelayed({ fetch(file, tries - 1, then) }, 2000)
            else -> then(null)
        }
    }

    /** It was said aloud: Telegram marks it as listened to. */
    fun played(id: Long) = ask("openMessageContent") { put("chat_id", prefs.chat).put("message_id", id) }

    /** Without a connection TDLib keeps it, and sends it when there is one. */
    fun say(voice: File, seconds: Int, caption: String) = post(JSONObject().put("@type", "inputMessageVoiceNote")
        .put("voice_note", JSONObject().put("@type", "inputVoiceNote").put("duration", seconds)
            .put("voice_note", JSONObject().put("@type", "inputFileLocal").put("path", voice.path)))
        .put("caption", JSONObject().put("@type", "formattedText").put("text", caption)), voice)

    fun write(text: String) = post(JSONObject().put("@type", "inputMessageText")
        .put("text", JSONObject().put("@type", "formattedText").put("text", text)), null)

    private fun post(content: JSONObject, file: File?) = ask("sendMessage", {
        put("chat_id", prefs.chat)
        put("topic_id", JSONObject().put("@type", "messageTopicForum").put("forum_topic_id", prefs.topic))
        put("input_message_content", content)
    }) { message ->
        if (file == null) return@ask
        if (message.failed) {
            Log.w("cot", "not sent: " + message.optString("message"))
            file.delete()
            listeners.toList().forEach { it.sent(false) }
        } else unsent[message.getLong("id")] = file
    }

    private fun sent(update: JSONObject, ok: Boolean) {
        val file = unsent.remove(update.getLong("old_message_id")) ?: return
        file.delete()
        listeners.toList().forEach { it.sent(ok) }
    }
}
