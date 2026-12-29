package cot.voice

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.Intent
import android.content.pm.ServiceInfo
import android.media.AudioAttributes
import android.media.AudioDeviceCallback
import android.media.AudioDeviceInfo
import android.media.AudioFocusRequest
import android.media.AudioManager
import android.media.MediaPlayer
import android.media.ToneGenerator
import android.os.Binder
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.os.PowerManager
import android.os.SystemClock
import android.speech.tts.TextToSpeech
import android.speech.tts.UtteranceProgressListener
import android.util.Log
import java.io.File
import java.util.Locale
import java.util.concurrent.ExecutorService
import java.util.concurrent.Executors

/** The conversation: it listens, sends what it hears and says the answers, with the screen off too. */
class TalkService : Service(), Telegram.Events {
    inner class Local : Binder() {
        val service get() = this@TalkService
    }

    private val main = Handler(Looper.getMainLooper())
    private lateinit var audio: AudioManager
    private lateinit var prefs: Prefs
    private var mic: Microphone? = null
    private var encoder: ExecutorService? = null
    private var tts: TextToSpeech? = null
    private var ttsReady = false
    private var tones: ToneGenerator? = null
    private var wake: PowerManager.WakeLock? = null
    private var focus: AudioFocusRequest? = null
    private var player: MediaPlayer? = null
    private val queue = ArrayDeque<Say>()
    private var now: Say? = null // what is sounding
    @Volatile private var speaking = false
    @Volatile private var spokeAt = 0L
    @Volatile var deaf = false // muted or paused, for the recording thread
        private set
    private var needsPhone = false
    private var wanted: String? = null // project to go to once its topics are known
    private var offlineSaid = false
    private var paused = false
    private var quiet = false // told to be silent until called by name
    private var activeAt = 0L // the latest anyone talked, here or there
    private var hearing = false

    var running = false
        private set
    var muted = false
        private set
    val project get() = Telegram.topics[prefs.topic].orEmpty()
    val projects get() = Telegram.topics.values.toList()
    val lines = ArrayDeque<String>() // the latest of the conversation, for the screen
    val listeners = LinkedHashSet<() -> Unit>()

    val status: Int
        get() = when {
            needsPhone -> R.string.s_phone
            !running -> R.string.s_off
            Telegram.step != Telegram.Step.READY && Telegram.step != Telegram.Step.STARTING -> R.string.s_login
            paused -> R.string.s_paused
            muted -> R.string.s_muted
            hearing -> R.string.s_hearing
            speaking -> R.string.s_speaking
            !Telegram.online -> R.string.s_connecting
            prefs.topic in Telegram.working -> R.string.s_working
            quiet -> R.string.s_quiet
            else -> R.string.s_idle
        }

    /** Something to say: a voice message of the bot, or a line of the app's own, by the phone's voice. */
    private class Say(val file: String?, val text: String, val id: Long)

    override fun onBind(intent: Intent?) = Local()

    override fun onCreate() {
        super.onCreate()
        audio = getSystemService(AudioManager::class.java)
        prefs = Prefs(this)
        Telegram.start(this)
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        if (intent?.action == END) end() else if (!running) begin(intent)
        return START_NOT_STICKY
    }

    private fun begin(intent: Intent?) {
        needsPhone = false
        wanted = intent?.getStringExtra("project")
        running = true
        if (!foreground()) return
        activeAt = SystemClock.elapsedRealtime()
        encoder = Executors.newSingleThreadExecutor()
        wake = getSystemService(PowerManager::class.java).newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "cot:voice")
            .apply { acquire(8 * 3600_000L) }
        route()
        audio.registerAudioDeviceCallback(devices, main)
        tts = TextToSpeech(this) { result ->
            main.post {
                ttsReady = result == TextToSpeech.SUCCESS
                tts?.setAudioAttributes(attributes())
                tts?.setOnUtteranceProgressListener(progress)
                next()
            }
        }
        listen(intent?.getStringExtra("pcm"))
        Telegram.listeners.add(this)
        goWanted()
        Telegram.catchUp(prefs.topic)
        main.postDelayed(offline, OFFLINE_AFTER)
        main.postDelayed(stillWorking, WORKING_EVERY)
        changed()
    }

    /** Android only lets the microphone start from the screen: from the car's, it may refuse. */
    private fun foreground(): Boolean {
        val sound = ServiceInfo.FOREGROUND_SERVICE_TYPE_MEDIA_PLAYBACK
        try {
            startForeground(1, notification(), sound or ServiceInfo.FOREGROUND_SERVICE_TYPE_MICROPHONE)
            return true
        } catch (e: SecurityException) {
            Log.w("cot", "no microphone from the background", e)
        }
        startForeground(1, notification(), sound) // promised by startForegroundService
        running = false
        stopForeground(STOP_FOREGROUND_REMOVE)
        stopSelf()
        askForPhone()
        return false
    }

    fun askForPhone() {
        needsPhone = true
        changed()
    }

    private fun listen(pcm: String?) {
        val silero = Silero(assets.open("silero_vad.onnx").use { it.readBytes() })
        val segmenter = Segmenter(silero, onStart = {
            main.post {
                hearing = true
                hush()
                changed()
            }
        }, onClip = { clip ->
            main.post { send(clip) }
        })
        var wasHearing = false
        mic = Microphone(pcm?.takeIf { BuildConfig.DEBUG }?.let { File(filesDir, it) }) { frame ->
            // On its own microphone the phone can't cancel what the car's speakers say: it waits its turn.
            val echo = !prefs.carMic && (speaking || SystemClock.elapsedRealtime() - spokeAt < 400)
            if (deaf || echo) segmenter.reset() else segmenter.add(frame, strict = speaking)
            if (wasHearing && !segmenter.hearing) main.post {
                hearing = false
                changed()
            }
            wasHearing = segmenter.hearing
        }
    }

    fun end() {
        if (running) {
            running = false
            main.removeCallbacksAndMessages(null)
            Telegram.listeners.remove(this)
            mic?.close()
            encoder?.shutdown()
            player?.release()
            tts?.shutdown()
            tones?.release()
            audio.unregisterAudioDeviceCallback(devices)
            focus?.let { audio.abandonAudioFocusRequest(it) }
            audio.clearCommunicationDevice()
            audio.mode = AudioManager.MODE_NORMAL
            wake?.release()
            mic = null; encoder = null; player = null; tts = null; tones = null; focus = null; wake = null
            queue.clear(); now = null; ttsReady = false; paused = false; muted = false; deaf = false;
            speaking = false; hearing = false; offlineSaid = false; quiet = false
        }
        stopForeground(STOP_FOREGROUND_REMOVE)
        stopSelf()
        changed()
    }

    override fun onDestroy() {
        if (running) end()
        super.onDestroy()
    }

    // --- sound -------------------------------------------------------------------------

    private fun attributes() = AudioAttributes.Builder()
        .setContentType(AudioAttributes.CONTENT_TYPE_SPEECH)
        .setUsage(if (prefs.carMic) AudioAttributes.USAGE_VOICE_COMMUNICATION else AudioAttributes.USAGE_ASSISTANT)
        .build()

    /** With the car's microphone it is a call for the car: both ways over its hands-free Bluetooth. */
    private fun route() {
        tones?.release()
        tones = runCatching {
            ToneGenerator(if (prefs.carMic) AudioManager.STREAM_VOICE_CALL else AudioManager.STREAM_MUSIC, 50)
        }.getOrNull()
        if (prefs.carMic) {
            audio.mode = AudioManager.MODE_IN_COMMUNICATION
            val order = listOf(
                AudioDeviceInfo.TYPE_BLUETOOTH_SCO, AudioDeviceInfo.TYPE_BLE_HEADSET,
                AudioDeviceInfo.TYPE_WIRED_HEADSET, AudioDeviceInfo.TYPE_USB_HEADSET,
                AudioDeviceInfo.TYPE_BUILTIN_SPEAKER,
            )
            val device = audio.availableCommunicationDevices.filter { it.type in order }.minByOrNull { order.indexOf(it.type) }
            if (device != null && device.id != audio.communicationDevice?.id) audio.setCommunicationDevice(device)
            takeFocus()
        } else {
            audio.clearCommunicationDevice()
            audio.mode = AudioManager.MODE_NORMAL
            focus?.let { audio.abandonAudioFocusRequest(it) }
            focus = null
        }
    }

    private fun takeFocus() {
        val kind = if (prefs.carMic) AudioManager.AUDIOFOCUS_GAIN else AudioManager.AUDIOFOCUS_GAIN_TRANSIENT_MAY_DUCK
        val request = focus ?: AudioFocusRequest.Builder(kind).setAudioAttributes(attributes())
            .setOnAudioFocusChangeListener({ change ->
                if (!prefs.carMic) return@setOnAudioFocusChangeListener
                when (change) { // a phone call, say; navigation only asks to duck
                    AudioManager.AUDIOFOCUS_LOSS, AudioManager.AUDIOFOCUS_LOSS_TRANSIENT -> pause(true)
                    AudioManager.AUDIOFOCUS_GAIN -> pause(false)
                }
            }, main).build().also { focus = it }
        audio.requestAudioFocus(request)
    }

    private fun pause(value: Boolean) {
        paused = value
        deaf = muted || paused
        if (value) {
            now?.let { queue.addFirst(it) } // said again afterwards
            if (now?.file == null) tts?.stop()
            silence()
        } else {
            route()
            next()
        }
        changed()
    }

    private val devices = object : AudioDeviceCallback() {
        override fun onAudioDevicesAdded(added: Array<out AudioDeviceInfo>?) = reroute()
        override fun onAudioDevicesRemoved(removed: Array<out AudioDeviceInfo>?) = reroute()
        private fun reroute() {
            if (running && !paused && prefs.carMic) route()
        }
    }

    private fun say(what: Say) {
        queue.addLast(what)
        next()
    }

    private fun say(text: Int) = say(Say(null, getString(text), 0))

    private fun next() {
        if (now != null || paused) return
        val what = queue.firstOrNull() ?: return
        if (what.file == null && !ttsReady) return // comes back when the voice is ready
        queue.removeFirst()
        now = what
        if (!prefs.carMic) takeFocus()
        speaking = true
        val ok = if (what.file != null) play(what, what.file) else {
            tts?.language = Locale.getDefault()
            tts?.speak(what.text, TextToSpeech.QUEUE_ADD, Bundle(), "line") == TextToSpeech.SUCCESS
        }
        if (!ok) done(what)
        changed()
    }

    private fun play(what: Say, file: String): Boolean = try {
        player = MediaPlayer().apply {
            setAudioAttributes(attributes())
            setDataSource(file)
            setOnCompletionListener { done(what) }
            setOnErrorListener { _, kind, extra ->
                Log.w("cot", "can't play: $kind $extra")
                done(what)
                true
            }
            prepare()
            start()
        }
        true
    } catch (e: Exception) { // a file that broke on its way
        Log.w("cot", "can't play", e)
        false
    }

    private fun done(what: Say) {
        if (now !== what) return
        silence()
        if (what.id != 0L) Telegram.played(what.id)
        next()
        if (now == null && !prefs.carMic) focus?.let { audio.abandonAudioFocusRequest(it) }
        changed()
    }

    private fun silence() {
        player?.release()
        player = null
        now = null
        if (speaking) spokeAt = SystemClock.elapsedRealtime()
        activeAt = SystemClock.elapsedRealtime()
        speaking = false
    }

    /** Someone talks over it: what it was saying, and what was to follow, counts as heard. */
    private fun hush() {
        (queue + listOfNotNull(now)).forEach { if (it.id != 0L) Telegram.played(it.id) }
        queue.clear()
        if (now == null) return
        if (now?.file == null) tts?.stop()
        silence()
    }

    private val progress = object : UtteranceProgressListener() {
        override fun onStart(id: String) {}
        override fun onDone(id: String) = over()
        @Deprecated("Deprecated in Java") override fun onError(id: String) = over()
        private fun over() {
            main.post { now?.takeIf { it.file == null }?.let { done(it) } }
        }
    }

    // --- the bot -------------------------------------------------------------------------

    private fun send(pcm: ShortArray) {
        val caption = when {
            quiet -> Telegram.QUIET
            SystemClock.elapsedRealtime() - activeAt > SILENCE -> Telegram.UNSURE
            else -> Telegram.MARK
        }
        val file = File(cacheDir, "said-${System.nanoTime()}.ogg")
        encoder?.execute {
            try {
                writeOpus(pcm, file)
                main.post { Telegram.say(file, (pcm.size / RATE).coerceAtLeast(1), caption) }
            } catch (e: Exception) {
                Log.e("cot", "could not encode", e)
                main.post { sent(false) }
            }
        }
    }

    private val offline = Runnable {
        if (!Telegram.online) {
            offlineSaid = true
            say(R.string.say_offline)
        }
    }

    private val stillWorking = object : Runnable {
        override fun run() { // so silence doesn't sound like it's broken
            if (prefs.topic in Telegram.working && Telegram.online && !speaking && !hearing && !paused) {
                tones?.startTone(ToneGenerator.TONE_PROP_BEEP, 60)
            }
            main.postDelayed(this, WORKING_EVERY)
        }
    }

    private var wasOnline = false

    /** Telegram's connection, its topics or what goes on in them. */
    override fun changed() {
        if (running && Telegram.online != wasOnline) {
            wasOnline = Telegram.online
            main.removeCallbacks(offline)
            if (!wasOnline) main.postDelayed(offline, OFFLINE_AFTER)
            else if (offlineSaid) {
                offlineSaid = false
                say(R.string.say_online)
            }
        }
        goWanted()
        if (running) getSystemService(NotificationManager::class.java).notify(1, notification())
        listeners.toList().forEach { it() }
    }

    override fun voice(topic: Int, id: Long, file: String, caption: String) {
        if (!running) return
        if (caption == Telegram.HERE) queue.clear() // it left the other project
        else if (topic != prefs.topic) return
        quiet = caption == Telegram.HUSHED
        say(Say(file, "", id))
    }

    override fun heard(topic: Int, text: String) {
        if (topic != prefs.topic) return
        quiet = false
        activeAt = SystemClock.elapsedRealtime()
        note(text)
        changed()
    }

    override fun sent(ok: Boolean) {
        if (ok) tones?.startTone(ToneGenerator.TONE_PROP_ACK, 120) else say(R.string.say_unsent)
    }

    private fun note(line: String) {
        lines.addLast(line)
        while (lines.size > 40) lines.removeFirst()
    }

    // --- the screen ------------------------------------------------------------------------

    fun choose(name: String) {
        val topic = Telegram.topics.entries.firstOrNull { it.value == name }?.key ?: return
        hush()
        prefs.topic = topic
        activeAt = SystemClock.elapsedRealtime()
        quiet = false
        say(Say(null, getString(R.string.say_project, name), 0))
        Telegram.catchUp(topic)
        changed()
    }

    private fun goWanted() {
        val name = wanted ?: return
        if (!running || Telegram.topics.isEmpty()) return
        wanted = null
        if (name != project) choose(name)
    }

    fun stopTask() {
        hush()
        Telegram.write("/stop")
        changed()
    }

    fun toggleMute() {
        if (paused) pause(false) else mute(!muted)
    }

    fun mute(value: Boolean) {
        if (paused && !value) pause(false)
        muted = value
        deaf = muted || paused
        changed()
    }

    fun micChanged() {
        if (!running) return
        focus?.let { audio.abandonAudioFocusRequest(it) }
        focus = null
        route()
        tts?.setAudioAttributes(attributes())
    }

    private fun notification(): Notification {
        val manager = getSystemService(NotificationManager::class.java)
        manager.createNotificationChannel(
            NotificationChannel("talk", getString(R.string.app_name), NotificationManager.IMPORTANCE_LOW)
        )
        val open = PendingIntent.getActivity(
            this, 0, Intent(this, MainActivity::class.java), PendingIntent.FLAG_IMMUTABLE
        )
        val end = PendingIntent.getService(
            this, 1, Intent(this, TalkService::class.java).setAction(END), PendingIntent.FLAG_IMMUTABLE
        )
        return Notification.Builder(this, "talk")
            .setSmallIcon(R.drawable.ic_mic)
            .setContentTitle(getString(status))
            .setContentText(project)
            .setContentIntent(open)
            .setOngoing(true)
            .setOnlyAlertOnce(true)
            .addAction(Notification.Action.Builder(null, getString(R.string.end), end).build())
            .build()
    }

    companion object {
        const val END = "cot.voice.END"
        private const val OFFLINE_AFTER = 10_000L
        private const val WORKING_EVERY = 20_000L
        private const val SILENCE = 120_000L // after this, the app must be called by name
    }
}
