package cot.voice

import android.Manifest
import android.app.Activity
import android.content.ComponentName
import android.content.Intent
import android.content.ServiceConnection
import android.content.pm.PackageManager
import android.os.Bundle
import android.os.IBinder
import android.text.InputType
import android.text.method.LinkMovementMethod
import android.text.util.Linkify
import android.view.Gravity
import android.view.View
import android.view.WindowInsets
import android.widget.Button
import android.widget.CheckBox
import android.widget.EditText
import android.widget.LinearLayout
import android.widget.PopupMenu
import android.widget.ScrollView
import android.widget.TextView
import android.widget.Toast

/** One screen with few, big buttons: everything else goes by voice. */
class MainActivity : Activity() {
    private lateinit var prefs: Prefs
    private var service: TalkService? = null
    private val shower: () -> Unit = { show() }
    private val events = object : Telegram.Events { // the service only passes them on while it runs
        override fun changed() = show()
        override fun voice(topic: Int, id: Long, file: String, caption: String) {}
        override fun heard(topic: Int, text: String) {}
        override fun sent(ok: Boolean) {}
    }
    private lateinit var status: TextView
    private lateinit var log: TextView
    private lateinit var scroll: ScrollView
    private lateinit var talk: Button
    private lateinit var mute: Button
    private lateinit var stop: Button
    private lateinit var project: Button
    private lateinit var logOut: Button
    private lateinit var login: LinearLayout
    private lateinit var question: TextView
    private lateinit var answer: EditText
    private lateinit var next: Button
    private var step: Telegram.Step? = null
    private lateinit var carMic: CheckBox

    private val connection = object : ServiceConnection {
        override fun onServiceConnected(name: ComponentName, binder: IBinder) {
            service = (binder as TalkService.Local).service.also { it.listeners.add(shower) }
            show()
        }

        override fun onServiceDisconnected(name: ComponentName) {
            service = null
        }
    }

    override fun onCreate(saved: Bundle?) {
        super.onCreate(saved)
        prefs = Prefs(this)
        if (BuildConfig.DEBUG && intent.hasExtra("fake")) { // in debug builds only: see FakeTelegram
            Telegram.start(this, Class.forName("cot.voice.FakeTelegram").getDeclaredConstructor().newInstance() as Backend)
        }
        Telegram.start(this)
        setContentView(build())
        show()
        if (BuildConfig.DEBUG && intent.hasExtra("pcm")) start()
    }

    private fun button(text: Int, tall: Int = 64, click: () -> Unit) = Button(this).apply {
        if (text != 0) setText(text)
        textSize = 18f
        isAllCaps = false
        minHeight = dp(tall)
        setOnClickListener { click() }
    }

    private fun dp(n: Int) = (n * resources.displayMetrics.density).toInt()

    private fun build(): View {
        status = TextView(this).apply {
            textSize = 30f
            gravity = Gravity.CENTER
            setPadding(0, dp(28), 0, dp(20))
        }
        project = button(0) { pickProject() }
        log = TextView(this).apply { textSize = 16f; setLineSpacing(dp(4).toFloat(), 1f); setTextIsSelectable(true) }
        scroll = ScrollView(this).apply { addView(log); setPadding(0, dp(12), 0, dp(12)) }
        talk = button(R.string.start, 88) { if (service?.running == true) command(TalkService.END) else start() }
        mute = button(R.string.mute, 72) { service?.toggleMute() }
        stop = button(R.string.stop_task) { service?.stopTask() }
        logOut = button(R.string.log_out) { Telegram.logOut() }
        question = TextView(this).apply {
            textSize = 18f
            autoLinkMask = Linkify.WEB_URLS
            movementMethod = LinkMovementMethod.getInstance()
        }
        answer = EditText(this).apply { textSize = 20f; isSingleLine = true }
        next = button(R.string.next) { answer() }
        login = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            listOf(question, answer, next).forEach { addView(it) }
        }
        carMic = CheckBox(this).apply {
            setText(R.string.mic_car)
            textSize = 16f
            isChecked = prefs.carMic
            setOnCheckedChangeListener { _, on -> prefs.carMic = on; service?.micChanged() }
        }
        return LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setOnApplyWindowInsetsListener { v, insets ->
                val bars = insets.getInsets(WindowInsets.Type.systemBars())
                v.setPadding(dp(16) + bars.left, bars.top, dp(16) + bars.right, dp(12) + bars.bottom)
                insets
            }
            addView(status)
            addView(login)
            addView(project)
            addView(scroll, LinearLayout.LayoutParams(LinearLayout.LayoutParams.MATCH_PARENT, 0, 1f))
            listOf(stop, mute, carMic, logOut, talk).forEach { addView(it) }
        }
    }

    private fun show() {
        val s = service
        val on = s?.running == true
        val ready = Telegram.step == Telegram.Step.READY
        showLogin()
        status.setText(s?.status ?: R.string.s_off)
        project.text = getString(R.string.project) + ": " + (s?.project?.ifEmpty { null } ?: "—")
        val text = s?.lines?.joinToString("\n\n").orEmpty()
        if (text != log.text.toString()) {
            log.text = text
            scroll.post { scroll.fullScroll(View.FOCUS_DOWN) }
        }
        listOf(carMic, talk).forEach { it.visibility = if (ready || on) View.VISIBLE else View.GONE }
        listOf(project, stop, mute).forEach { it.visibility = if (on) View.VISIBLE else View.GONE }
        logOut.visibility = if (ready && !on) View.VISIBLE else View.GONE
        talk.setText(if (on) R.string.end else R.string.start)
        mute.setText(if (s?.muted == true || s?.status == R.string.s_paused) R.string.unmute else R.string.mute)
    }

    private fun pickProject() {
        val s = service ?: return
        PopupMenu(this, project).apply {
            s.projects.forEach { menu.add(it) }
            setOnMenuItemClickListener { s.choose(it.title.toString()); show(); true }
            show()
        }
    }

    private fun showLogin() {
        val now = Telegram.step
        login.visibility = if (now == Telegram.Step.READY) View.GONE else View.VISIBLE
        if (now == step) return
        step = now
        question.setText(
            when (now) {
                Telegram.Step.API_ID -> R.string.ask_api_id
                Telegram.Step.API_HASH -> R.string.ask_api_hash
                Telegram.Step.PHONE -> R.string.ask_phone
                Telegram.Step.CODE -> R.string.ask_code
                Telegram.Step.PASSWORD -> R.string.ask_password
                Telegram.Step.GROUP -> R.string.ask_group
                Telegram.Step.UNKNOWN -> R.string.login_unknown
                else -> R.string.s_connecting
            }
        )
        val typed = now in setOf(
            Telegram.Step.API_ID, Telegram.Step.API_HASH, Telegram.Step.PHONE, Telegram.Step.CODE, Telegram.Step.PASSWORD
        )
        answer.visibility = if (typed) View.VISIBLE else View.GONE
        next.visibility = if (typed || now == Telegram.Step.GROUP) View.VISIBLE else View.GONE
        next.setText(if (typed) R.string.next else R.string.pick_group)
        answer.text.clear()
        answer.inputType = when (now) {
            Telegram.Step.API_ID, Telegram.Step.CODE -> InputType.TYPE_CLASS_NUMBER
            Telegram.Step.PHONE -> InputType.TYPE_CLASS_PHONE
            Telegram.Step.PASSWORD -> InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_PASSWORD
            else -> InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_FLAG_NO_SUGGESTIONS
        }
    }

    private fun answer() {
        if (Telegram.step == Telegram.Step.GROUP) return pickGroup()
        Telegram.answer(answer.text.toString()) { Toast.makeText(this, it, Toast.LENGTH_LONG).show() }
    }

    private fun pickGroup() {
        val groups = Telegram.groups().entries.toList()
        if (groups.isEmpty()) Toast.makeText(this, R.string.no_groups, Toast.LENGTH_LONG).show()
        PopupMenu(this, next).apply {
            groups.forEachIndexed { i, group -> menu.add(0, i, i, group.value) }
            setOnMenuItemClickListener { Telegram.choose(groups[it.itemId].key); true }
            show()
        }
    }

    private fun start() {
        val needed = listOf(
            Manifest.permission.RECORD_AUDIO, Manifest.permission.BLUETOOTH_CONNECT, Manifest.permission.POST_NOTIFICATIONS
        ).filter { checkSelfPermission(it) != PackageManager.PERMISSION_GRANTED }
        if (needed.isNotEmpty() && !asked) {
            asked = true
            requestPermissions(needed.toTypedArray(), 1)
            return
        }
        if (checkSelfPermission(Manifest.permission.RECORD_AUDIO) != PackageManager.PERMISSION_GRANTED) {
            asked = false
            Toast.makeText(this, R.string.need_mic, Toast.LENGTH_LONG).show()
            return
        }
        val go = Intent(this, TalkService::class.java)
        if (BuildConfig.DEBUG) go.putExtra("pcm", intent.getStringExtra("pcm"))
        startForegroundService(go)
    }

    private var asked = false

    override fun onRequestPermissionsResult(code: Int, permissions: Array<out String>, results: IntArray) = start()

    private fun command(action: String) {
        startService(Intent(this, TalkService::class.java).setAction(action))
    }

    override fun onStart() {
        super.onStart()
        Telegram.listeners.add(events)
        show()
        bindService(Intent(this, TalkService::class.java), connection, BIND_AUTO_CREATE)
    }

    override fun onStop() {
        service?.listeners?.remove(shower)
        Telegram.listeners.remove(events)
        unbindService(connection)
        service = null
        super.onStop()
    }
}
