package cot.voice

import android.os.Handler
import android.os.SystemClock
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.Response
import okhttp3.WebSocket
import okhttp3.WebSocketListener
import okio.ByteString
import okio.ByteString.Companion.toByteString
import org.json.JSONObject
import java.nio.ByteBuffer
import java.nio.ByteOrder
import java.security.SecureRandom
import java.util.concurrent.TimeUnit

/**
 * The connection to the bot (its side: cot/voiceapp.py). It comes back by itself, and what was
 * said meanwhile goes then. Everything here runs on [main]'s thread.
 */
class Link(private val url: String, private val token: String, private val main: Handler, private val on: Events) {
    interface Events {
        fun connected()
        fun disconnected()
        fun refused()
        fun message(msg: JSONObject)
    }

    private class Clip(val data: ByteString, val at: Long)

    private val http = OkHttpClient.Builder()
        .pingInterval(15, TimeUnit.SECONDS).connectTimeout(10, TimeUnit.SECONDS).build()
    private val clips = LinkedHashMap<String, Clip>() // not taken by the bot yet
    private var socket: WebSocket? = null
    private var open = false
    private var closed = false
    private var wait = 1000L
    private val retry = Runnable { connect() }

    fun connect() {
        if (closed) return
        val request = Request.Builder().url("$url/voice").header("Authorization", "Bearer $token").build()
        socket = http.newWebSocket(request, object : WebSocketListener() {
            override fun onOpen(webSocket: WebSocket, response: Response) = mine(webSocket) {
                open = true
                wait = 1000L
                on.connected()
                val now = SystemClock.elapsedRealtime()
                clips.values.removeAll { now - it.at > TOO_OLD }
                clips.values.forEach { webSocket.send(it.data) }
            }

            override fun onMessage(webSocket: WebSocket, text: String) = mine(webSocket) {
                val msg = JSONObject(text)
                if (msg.getString("t") == "got") clips.remove(msg.getString("id"))
                on.message(msg)
            }

            override fun onClosing(webSocket: WebSocket, code: Int, reason: String) {
                webSocket.close(1000, null)
                mine(webSocket) { lost() }
            }

            override fun onFailure(webSocket: WebSocket, t: Throwable, response: Response?) = mine(webSocket) {
                if (response?.code == 401) {
                    closed = true
                    on.refused()
                } else lost()
            }
        })
    }

    private fun mine(from: WebSocket, run: () -> Unit) {
        main.post { if (from === socket && !closed) run() }
    }

    private fun lost() {
        socket = null
        if (open) on.disconnected()
        open = false
        main.removeCallbacks(retry)
        main.postDelayed(retry, wait)
        wait = (wait * 2).coerceAtMost(15_000)
    }

    fun send(msg: JSONObject) {
        if (open) socket?.send(msg.toString())
    }

    fun say(pcm: ShortArray) {
        val id = ByteArray(16).also { SecureRandom().nextBytes(it) }
        val data = ByteBuffer.allocate(16 + pcm.size * 2).order(ByteOrder.LITTLE_ENDIAN).put(id)
        pcm.forEach { data.putShort(it) }
        val bytes = data.array().toByteString()
        clips[id.toByteString().hex()] = Clip(bytes, SystemClock.elapsedRealtime())
        if (open) socket?.send(bytes)
    }

    fun close() {
        send(JSONObject().put("t", "bye"))
        closed = true
        main.removeCallbacks(retry)
        socket?.close(1000, null)
        http.dispatcher.executorService.shutdown()
    }

    private companion object {
        const val TOO_OLD = 10 * 60_000L
    }
}
