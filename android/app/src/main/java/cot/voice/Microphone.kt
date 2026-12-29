package cot.voice

import android.annotation.SuppressLint
import android.media.AudioFormat
import android.media.AudioRecord
import android.media.MediaRecorder
import android.util.Log
import java.io.File

/** Reads the microphone in a thread of its own, frame by frame. The debug build can read a file instead. */
class Microphone(private val file: File?, private val onFrame: (ShortArray) -> Unit) {
    @Volatile private var running = true
    private val thread = Thread({ if (file != null) replay(file) else record() }, "microphone").apply { start() }

    @SuppressLint("MissingPermission") // the activity asks for it before starting the service
    private fun record() {
        android.os.Process.setThreadPriority(android.os.Process.THREAD_PRIORITY_AUDIO)
        while (running) {
            var recorder: AudioRecord? = null
            try {
                val min = AudioRecord.getMinBufferSize(RATE, AudioFormat.CHANNEL_IN_MONO, AudioFormat.ENCODING_PCM_16BIT)
                recorder = AudioRecord(
                    MediaRecorder.AudioSource.VOICE_COMMUNICATION, // cancels the echo of what the phone says
                    RATE, AudioFormat.CHANNEL_IN_MONO, AudioFormat.ENCODING_PCM_16BIT, maxOf(min, FRAME * 2 * 16),
                )
                recorder.startRecording()
                while (running) {
                    val frame = ShortArray(FRAME)
                    var n = 0
                    while (n < FRAME) {
                        val got = recorder.read(frame, n, FRAME - n)
                        if (got <= 0) throw IllegalStateException("read: $got")
                        n += got
                    }
                    onFrame(frame)
                }
            } catch (e: Exception) { // another app took it, the Bluetooth device went…
                Log.w("cot", "microphone lost, trying again", e)
                if (running) Thread.sleep(1000)
            } finally {
                recorder?.release()
            }
        }
    }

    private fun replay(file: File) {
        val bytes = file.readBytes()
        var at = 0
        while (running) {
            val frame = ShortArray(FRAME) {
                val i = at + it * 2
                if (i + 1 < bytes.size) ((bytes[i + 1].toInt() shl 8) or (bytes[i].toInt() and 0xff)).toShort() else 0
            }
            at += FRAME * 2
            onFrame(frame)
            Thread.sleep(FRAME * 1000L / RATE)
        }
    }

    fun close() {
        running = false
        thread.join(1500)
    }
}
