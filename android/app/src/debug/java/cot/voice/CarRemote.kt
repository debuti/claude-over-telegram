package cot.voice

import android.content.BroadcastReceiver
import android.content.ComponentName
import android.content.Context
import android.content.Intent
import android.media.browse.MediaBrowser
import android.media.session.MediaController
import android.util.Log

/**
 * Stands in for Android Auto in tests, driving the app the way it does:
 * adb shell am broadcast -n cot.voice.debug/cot.voice.CarRemote --es do play|pause|stop|task|list|<project>
 */
class CarRemote : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent) {
        val what = intent.getStringExtra("do") ?: return
        val app = context.applicationContext
        val ready = browser?.takeIf { it.isConnected }
        if (ready != null) return act(app, ready, what)
        browser = MediaBrowser(app, ComponentName(app, CarService::class.java), object : MediaBrowser.ConnectionCallback() {
            override fun onConnected() = act(app, browser!!, what)
            override fun onConnectionFailed() {
                Log.i("cotcar", "refused")
            }
        }, null).also { it.connect() }
    }

    private fun act(app: Context, browser: MediaBrowser, what: String) {
        val controls = MediaController(app, browser.sessionToken).transportControls
        when (what) {
            "play" -> controls.play()
            "pause" -> controls.pause()
            "stop" -> controls.stop()
            "task" -> controls.sendCustomAction("stop_task", null)
            "list" -> browser.subscribe(browser.root, object : MediaBrowser.SubscriptionCallback() {
                override fun onChildrenLoaded(parent: String, children: MutableList<MediaBrowser.MediaItem>) {
                    Log.i("cotcar", children.joinToString { it.mediaId.orEmpty() })
                }
            })
            else -> controls.playFromMediaId(what, null)
        }
    }

    private companion object {
        var browser: MediaBrowser? = null
    }
}
