package cot.voice

import ai.onnxruntime.OnnxTensor
import ai.onnxruntime.OrtEnvironment
import ai.onnxruntime.OrtSession
import java.nio.FloatBuffer
import java.nio.LongBuffer

/** Silero VAD (MIT, github.com/snakers4/silero-vad), a small network that holds up in a car's noise. */
class Silero(model: ByteArray) : Detector, AutoCloseable {
    private val env = OrtEnvironment.getEnvironment().apply { setTelemetry(false) }
    private val session = env.createSession(
        model, OrtSession.SessionOptions().apply { setIntraOpNumThreads(1); setInterOpNumThreads(1) },
    )
    private val rate = OnnxTensor.createTensor(env, LongBuffer.wrap(longArrayOf(RATE.toLong())), longArrayOf())
    private var state = FloatArray(2 * 128)
    private val input = FloatArray(CONTEXT + FRAME) // each frame goes with the end of the one before

    override fun speech(frame: ShortArray): Float {
        input.copyInto(input, 0, FRAME, FRAME + CONTEXT)
        for (i in 0 until FRAME) input[CONTEXT + i] = frame[i] / 32768f
        OnnxTensor.createTensor(env, FloatBuffer.wrap(input), longArrayOf(1, input.size.toLong())).use { x ->
            OnnxTensor.createTensor(env, FloatBuffer.wrap(state), longArrayOf(2, 1, 128)).use { s ->
                session.run(mapOf("input" to x, "state" to s, "sr" to rate)).use { out ->
                    val next = FloatArray(state.size)
                    (out[1] as OnnxTensor).floatBuffer.get(next)
                    state = next
                    return (out[0] as OnnxTensor).floatBuffer.get(0)
                }
            }
        }
    }

    override fun close() {
        rate.close()
        session.close()
    }

    private companion object {
        const val CONTEXT = 64
    }
}
