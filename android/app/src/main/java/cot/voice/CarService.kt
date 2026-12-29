package cot.voice

import android.app.ForegroundServiceStartNotAllowedException
import android.content.ComponentName
import android.content.Intent
import android.content.ServiceConnection
import android.media.MediaDescription
import android.media.MediaMetadata
import android.media.browse.MediaBrowser
import android.media.session.MediaSession
import android.media.session.PlaybackState
import android.os.Bundle
import android.os.IBinder
import android.service.media.MediaBrowserService

/**
 * The conversation on Android Auto's screen, as a media app: the only kind it takes from outside
 * Google Play (with its developer setting "Unknown sources"). Play listens, pause mutes (also with
 * the steering wheel's buttons), and the list to browse is the projects.
 */
class CarService : MediaBrowserService() {
    private lateinit var session: MediaSession
    private var talk: TalkService? = null
    private var shown = listOf<String>()

    private val connection = object : ServiceConnection {
        override fun onServiceConnected(name: ComponentName, binder: IBinder) {
            talk = (binder as TalkService.Local).service.also { it.listeners.add(show) }
            show()
        }

        override fun onServiceDisconnected(name: ComponentName) {
            talk = null
        }
    }

    override fun onCreate() {
        super.onCreate()
        session = MediaSession(this, "cot").apply {
            setCallback(object : MediaSession.Callback() {
                override fun onPlay() {
                    val t = talk
                    if (t?.running == true) t.mute(false) else start(null)
                }

                override fun onPause() {
                    talk?.mute(true)
                }

                override fun onStop() {
                    talk?.end()
                }

                override fun onPlayFromMediaId(id: String, extras: Bundle?) {
                    val t = talk
                    if (t?.running == true) t.choose(id) else start(id)
                }

                override fun onCustomAction(action: String, extras: Bundle?) {
                    if (action == STOP_TASK) talk?.stopTask()
                }
            })
            isActive = true
        }
        sessionToken = session.sessionToken
        bindService(Intent(this, TalkService::class.java), connection, BIND_AUTO_CREATE)
    }

    private fun start(project: String?) {
        try {
            startForegroundService(Intent(this, TalkService::class.java).putExtra("project", project))
        } catch (e: ForegroundServiceStartNotAllowedException) {
            talk?.askForPhone()
        }
    }

    private val show: () -> Unit = {
        talk?.let { t ->
            val state = if (t.running && !t.deaf) PlaybackState.STATE_PLAYING else PlaybackState.STATE_PAUSED
            session.setPlaybackState(
                PlaybackState.Builder()
                    .setState(state, PlaybackState.PLAYBACK_POSITION_UNKNOWN, 0f)
                    .setActions(
                        PlaybackState.ACTION_PLAY or PlaybackState.ACTION_PAUSE or PlaybackState.ACTION_PLAY_PAUSE or
                            PlaybackState.ACTION_STOP or PlaybackState.ACTION_PLAY_FROM_MEDIA_ID
                    )
                    .addCustomAction(STOP_TASK, getString(R.string.stop_task), R.drawable.ic_stop)
                    .build()
            )
            session.setMetadata(
                MediaMetadata.Builder()
                    .putString(MediaMetadata.METADATA_KEY_TITLE, getString(t.status))
                    .putString(MediaMetadata.METADATA_KEY_ARTIST, t.project.ifEmpty { getString(R.string.app_name) })
                    .build()
            )
            if (t.projects != shown) {
                shown = t.projects
                notifyChildrenChanged(ROOT)
            }
        }
    }

    override fun onGetRoot(client: String, uid: Int, hints: Bundle?): BrowserRoot? =
        if (client in CLIENTS || client == packageName) BrowserRoot(ROOT, null) else null

    override fun onLoadChildren(parent: String, result: Result<MutableList<MediaBrowser.MediaItem>>) {
        val names = talk?.projects?.ifEmpty { null } ?: Prefs(this).projects
        result.sendResult(names.map {
            MediaBrowser.MediaItem(
                MediaDescription.Builder().setMediaId(it).setTitle(it).build(), MediaBrowser.MediaItem.FLAG_PLAYABLE
            )
        }.toMutableList())
    }

    override fun onDestroy() {
        talk?.listeners?.remove(show)
        unbindService(connection)
        session.release()
        super.onDestroy()
    }

    private companion object {
        const val ROOT = "projects"
        const val STOP_TASK = "stop_task"
        val CLIENTS = setOf("com.google.android.projection.gearhead", "com.android.systemui")
    }
}
