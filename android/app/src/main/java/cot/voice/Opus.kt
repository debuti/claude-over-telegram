package cot.voice

import android.media.MediaCodec
import android.media.MediaFormat
import android.media.MediaMuxer
import java.io.File
import java.nio.ByteOrder

/** Writes a clip as OGG/Opus, what Telegram's voice messages are. Takes a moment: not for the main thread. */
fun writeOpus(pcm: ShortArray, to: File) {
    val format = MediaFormat.createAudioFormat(MediaFormat.MIMETYPE_AUDIO_OPUS, RATE, 1)
        .apply { setInteger(MediaFormat.KEY_BIT_RATE, 32_000) }
    val codec = MediaCodec.createEncoderByType(MediaFormat.MIMETYPE_AUDIO_OPUS)
    val muxer = MediaMuxer(to.path, MediaMuxer.OutputFormat.MUXER_OUTPUT_OGG)
    try {
        codec.configure(format, null, null, MediaCodec.CONFIGURE_FLAG_ENCODE)
        codec.start()
        val info = MediaCodec.BufferInfo()
        var at = 0
        var fed = false
        var track = -1
        while (true) {
            if (!fed) {
                val i = codec.dequeueInputBuffer(10_000)
                if (i >= 0) {
                    val room = codec.getInputBuffer(i)!!.order(ByteOrder.nativeOrder()).asShortBuffer()
                    val n = minOf(room.remaining(), pcm.size - at)
                    room.put(pcm, at, n)
                    fed = at + n == pcm.size
                    codec.queueInputBuffer(
                        i, 0, n * 2, at * 1_000_000L / RATE, if (fed) MediaCodec.BUFFER_FLAG_END_OF_STREAM else 0
                    )
                    at += n
                }
            }
            val o = codec.dequeueOutputBuffer(info, 10_000)
            if (o == MediaCodec.INFO_OUTPUT_FORMAT_CHANGED) {
                track = muxer.addTrack(codec.outputFormat)
                muxer.start()
            } else if (o >= 0) {
                if (info.size > 0 && info.flags and MediaCodec.BUFFER_FLAG_CODEC_CONFIG == 0) {
                    muxer.writeSampleData(track, codec.getOutputBuffer(o)!!, info)
                }
                codec.releaseOutputBuffer(o, false)
                if (info.flags and MediaCodec.BUFFER_FLAG_END_OF_STREAM != 0) break
            }
        }
        muxer.stop()
    } finally {
        codec.release()
        muxer.release()
    }
}
