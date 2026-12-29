package cot.voice

import android.Manifest
import android.app.Activity
import android.content.ClipboardManager
import android.content.ComponentName
import android.content.Intent
import android.content.ServiceConnection
import android.content.pm.PackageManager
import android.graphics.Color
import android.os.Bundle
import android.os.IBinder
import android.view.Gravity
import android.view.View
import android.view.WindowInsets
import android.widget.Button
import android.widget.CheckBox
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
    private lateinit var status: TextView
    private lateinit var log: TextView
    private lateinit var scroll: ScrollView
    private lateinit var talk: Button
    private lateinit var mute: Button
    private lateinit var stop: Button
    private lateinit var project: Button
    private lateinit var pair: Button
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
        setContentView(build())
        if (BuildConfig.DEBUG) intent.getStringExtra("code")?.let { prefs.pair(it) }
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
        pair = button(R.string.paste_code) { paste() }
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
            addView(project)
            addView(scroll, LinearLayout.LayoutParams(LinearLayout.LayoutParams.MATCH_PARENT, 0, 1f))
            listOf(stop, mute, carMic, pair, talk).forEach { addView(it) }
        }
    }

    private fun show() {
        val s = service
        val on = s?.running == true
        val paired = prefs.token.isNotEmpty()
        status.setText(s?.status ?: R.string.s_off)
        project.text = getString(R.string.project) + ": " + (s?.project?.ifEmpty { null } ?: "—")
        val text = s?.lines?.joinToString("\n\n").orEmpty()
        if (text != log.text.toString()) {
            log.text = text
            scroll.post { scroll.fullScroll(View.FOCUS_DOWN) }
        }
        listOf(project, stop, mute).forEach { it.visibility = if (on) View.VISIBLE else View.GONE }
        pair.visibility = if (on) View.GONE else View.VISIBLE
        talk.isEnabled = paired
        talk.setText(if (on) R.string.end else R.string.start)
        mute.setText(if (s?.muted == true || s?.status == R.string.s_paused) R.string.unmute else R.string.mute)
        status.setTextColor(if (s?.status == R.string.s_refused) Color.RED else log.currentTextColor)
    }

    private fun pickProject() {
        val s = service ?: return
        PopupMenu(this, project).apply {
            s.projects.forEach { menu.add(it) }
            setOnMenuItemClickListener { s.choose(it.title.toString()); show(); true }
            show()
        }
    }

    private fun paste() {
        val clip = getSystemService(ClipboardManager::class.java).primaryClip
        val code = clip?.takeIf { it.itemCount > 0 }?.getItemAt(0)?.coerceToText(this)?.toString().orEmpty()
        val ok = prefs.pair(code)
        Toast.makeText(this, if (ok) R.string.paired else R.string.bad_code, Toast.LENGTH_LONG).show()
        show()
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
        bindService(Intent(this, TalkService::class.java), connection, BIND_AUTO_CREATE)
    }

    override fun onStop() {
        service?.listeners?.remove(shower)
        unbindService(connection)
        service = null
        super.onStop()
    }
}
