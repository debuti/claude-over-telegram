package cot.voice

/** Tells speech from the rest, frame by frame: the odds that one of [FRAME] samples holds a voice. */
fun interface Detector {
    fun speech(frame: ShortArray): Float
}

const val RATE = 16000
const val FRAME = 512 // 32 ms at 16 kHz: what Silero takes

/**
 * Cuts the microphone's sound into things said: from a bit before the voice starts until a pause.
 * Not thread safe: only the recording thread calls it.
 */
class Segmenter(private val detector: Detector, private val onStart: () -> Unit, private val onClip: (ShortArray) -> Unit) {
    private val before = ArrayDeque<ShortArray>()
    private val clip = ArrayList<ShortArray>()
    private var inARow = 0
    private var voiced = 0
    private var silent = 0
    var hearing = false
        private set

    /** [strict]: the phone is talking, so only a clear and lasting voice counts, not its own echo. */
    fun add(frame: ShortArray, strict: Boolean = false) {
        val p = detector.speech(frame)
        if (!hearing) {
            before.addLast(frame)
            if (before.size > BEFORE) before.removeFirst()
            inARow = if (p > (if (strict) 0.8f else 0.5f)) inARow + 1 else 0
            if (inARow < (if (strict) START_STRICT else START)) return
            hearing = true
            clip.addAll(before)
            before.clear()
            voiced = inARow
            silent = 0
            onStart()
            return
        }
        clip.add(frame)
        if (p > 0.35f) {
            voiced++
            silent = 0
        } else silent++
        if (silent >= PAUSE || clip.size >= LONGEST) finish()
    }

    fun reset() {
        hearing = false
        inARow = 0
        clip.clear()
        before.clear()
    }

    private fun finish() {
        val frames = clip.toList()
        val enough = voiced >= SHORTEST
        reset()
        if (!enough) return
        val out = ShortArray(frames.size * FRAME)
        frames.forEachIndexed { i, f -> f.copyInto(out, i * FRAME) }
        onClip(out)
    }

    private companion object {
        const val BEFORE = 14 // frames kept from before the voice was noticed: 450 ms
        const val START = 3
        const val START_STRICT = 11 // 350 ms
        const val PAUSE = 36 // 1.15 s: room to think in the middle of a sentence
        const val SHORTEST = 6 // 200 ms: a "sí"
        const val LONGEST = 1900 // a minute; what goes on makes another clip
    }
}
