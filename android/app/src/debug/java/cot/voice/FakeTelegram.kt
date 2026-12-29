package cot.voice

import org.json.JSONArray
import org.json.JSONObject
import java.io.File
import java.util.concurrent.LinkedBlockingQueue
import java.util.concurrent.TimeUnit

/**
 * Stands in for Telegram and the bot in tests, without an account: any login will do, and the bot
 * answers each voice message with itself. adb shell am start -n cot.voice.debug/cot.voice.MainActivity --es fake 1
 */
class FakeTelegram : Backend {
    private val out = LinkedBlockingQueue<String>()
    private var id = 100L
    private var clips = 0
    private val files = HashMap<Int, String>()

    override fun receive(): String? = out.poll(1, TimeUnit.SECONDS)

    override fun open() = state("WaitTdlibParameters")

    private fun put(json: String) = out.add(json).let {}
    private fun state(name: String) =
        put("""{"@type":"updateAuthorizationState","authorization_state":{"@type":"authorizationState$name"}}""")

    private fun voice(topic: Int, path: String, caption: String): String {
        files[files.size + 1] = File(path).copyTo(File("$path.${files.size}")).path // the app deletes the one it sent
        return message(topic, """{"@type":"messageVoiceNote","is_listened":false,"caption":{"text":"$caption"},
            "voice_note":{"voice":{"id":${files.size}}}}""")
    }

    private fun message(topic: Int, content: String) = """{"@type":"message","id":${++id},"chat_id":-5,
        "date":${System.currentTimeMillis() / 1000},"topic_id":{"forum_topic_id":$topic},"content":$content}"""

    private fun news(message: String) = put("""{"@type":"updateNewMessage","message":$message}""")

    override fun send(request: String) {
        val ask = JSONObject(request)
        val content = ask.optJSONObject("input_message_content")
        val topic = ask.optJSONObject("topic_id")?.optInt("forum_topic_id") ?: 0
        var after = {}
        val answer = when (ask.getString("@type")) {
            "setTdlibParameters" -> ok { state("WaitPhoneNumber") }
            "setAuthenticationPhoneNumber" -> ok { state("WaitCode") }
            "checkAuthenticationCode" ->
                if (ask.getString("code") == "0") """{"@type":"error","message":"PHONE_CODE_INVALID"}""" else ok { state("WaitPassword") }
            "checkAuthenticationPassword" -> ok {
                put("""{"@type":"updateConnectionState","state":{"@type":"connectionStateReady"}}""")
                state("Ready")
            }
            "loadChats" -> {
                put("""{"@type":"updateSupergroup","supergroup":{"id":5,"is_forum":true}}""")
                put("""{"@type":"updateNewChat","chat":{"id":-5,"title":"Bot","type":{"supergroup_id":5}}}""")
                """{"@type":"error","message":"no more"}"""
            }
            "getForumTopics" -> JSONObject().put("@type", "forumTopics").put("topics", JSONArray(
                listOf(7 to "🟢·5️⃣·>60m·alpha·🧐", 8 to "💤·beta·🙂(🤓)", 1 to "🏠 General").map { (n, name) ->
                    JSONObject().put("info", JSONObject().put("forum_topic_id", n).put("name", name).put("is_general", n == 1))
                })).toString()
            "getForumTopicHistory" -> """{"@type":"messages","messages":[]}"""
            "downloadFile" -> """{"@type":"file","local":{"is_downloading_completed":true,"path":"${files[ask.getInt("file_id")]}"}}"""
            "sendMessage" -> {
                val file = content!!.optJSONObject("voice_note")?.getJSONObject("voice_note")?.getString("path")
                val mine = id + 1
                val sent = message(topic, """{"@type":"messageText","text":{"text":""}}""")
                if (file != null) {
                    val said = listOf(Telegram.MARK, Telegram.HERE, Telegram.HUSHED)[clips++ % 3]
                    val reply = voice(if (said == Telegram.HERE) 8 else topic, file, said)
                    val caption = content.getJSONObject("caption").getString("text")
                    after = {
                        put("""{"@type":"updateMessageSendSucceeded","old_message_id":$mine,"message":$sent}""")
                        news(message(topic, """{"@type":"messageText","text":{"text":"🎙 clip ($caption), answered $said"}}"""))
                        news(reply)
                    }
                } else android.util.Log.i("cotfake", "text: " + content.getJSONObject("text").getString("text"))
                sent
            }
            "openMessageContent" -> ok { android.util.Log.i("cotfake", "listened: " + ask.getLong("message_id")) }
            else -> """{"@type":"ok"}"""
        }
        if (ask.has("@extra")) put(JSONObject(answer).put("@extra", ask.getLong("@extra")).toString())
        after()
    }

    private fun ok(then: () -> Unit): String {
        then()
        return """{"@type":"ok"}"""
    }
}
