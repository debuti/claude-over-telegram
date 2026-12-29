package cot.voice

import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test
import java.io.File
import java.util.Random

class SegmenterTest {
    private val clips = ArrayList<ShortArray>()
    private var starts = 0

    private fun feed(sound: ShortArray, detector: Detector, strict: Boolean = false) {
        val s = Segmenter(detector, { starts++ }, { clips.add(it) })
        for (i in 0 until sound.size / FRAME) s.add(sound.copyOfRange(i * FRAME, (i + 1) * FRAME), strict)
    }

    /** Two sentences with two seconds between them: tests/resources/two.pcm, made with Piper. */
    private fun sentences(noise: Double): ShortArray {
        val bytes = javaClass.getResourceAsStream("/two.pcm")!!.readBytes()
        val random = Random(1)
        var low = 0.0 // low-pitched, like a car's
        return ShortArray(bytes.size / 2) {
            low = 0.97 * low + 0.03 * random.nextGaussian()
            val v = (bytes[it * 2 + 1].toInt() shl 8) or (bytes[it * 2].toInt() and 0xff)
            (v + low * noise).toInt().coerceIn(-32768, 32767).toShort()
        }
    }

    private fun silero() = Silero(File("src/main/assets/silero_vad.onnx").readBytes())

    @Test fun cutsAtThePauseBetweenSentences() {
        feed(sentences(0.0), silero())
        assertEquals(2, clips.size)
        assertTrue(clips.all { it.size > RATE })
    }

    @Test fun alsoInTheNoiseOfACar() {
        feed(sentences(12000.0), silero())
        assertEquals(2, clips.size)
    }

    @Test fun noiseAloneIsNotSpeech() {
        feed(ShortArray(RATE * 10).also { val r = Random(2); for (i in it.indices) it[i] = (r.nextGaussian() * 2500).toInt().toShort() }, silero())
        assertEquals(0, starts)
    }

    @Test fun whileThePhoneTalksOnlyALastingVoiceInterrupts() {
        var n = 0
        val blip = Detector { if (n++ in 10..16) 0.95f else 0f }
        feed(ShortArray(RATE * 4), blip, strict = true)
        assertEquals(0, starts)
        n = 0
        feed(ShortArray(RATE * 4), blip)
        assertEquals(1, starts)
    }
}
