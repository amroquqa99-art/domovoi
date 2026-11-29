package com.domovoi.app.listenalong

import com.domovoi.app.net.ApiClient
import com.domovoi.app.net.DomovoiJson
import com.domovoi.app.ui.screens.music.listenersLine
import com.domovoi.app.ui.screens.music.showsJoin
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.launch
import kotlinx.coroutines.runBlocking
import kotlinx.serialization.json.jsonObject
import kotlinx.serialization.json.jsonPrimitive
import okhttp3.mockwebserver.Dispatcher
import okhttp3.mockwebserver.MockResponse
import okhttp3.mockwebserver.MockWebServer
import okhttp3.mockwebserver.RecordedRequest
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Assert.fail
import org.junit.Test
import java.util.concurrent.ConcurrentLinkedQueue
import java.util.concurrent.CopyOnWriteArrayList

/**
 * Listen along against a stand-in house (LISTEN-ALONG.md §2/§9, as built on
 * main in cdd92e7a): join → heartbeat → leave, the hand-off, the house
 * ending it, the silent re-join after not_listening, refusals by code, the
 * stream dropping, and the rule with the phone's own player.
 */
class ListenAlongTest {
    private val requests = CopyOnWriteArrayList<String>()
    private val bodies = CopyOnWriteArrayList<String>()

    /** Heartbeat answers queued first, then [lastHeartbeat] every time. */
    private val heartbeats = ConcurrentLinkedQueue<String>()
    @Volatile private var lastHeartbeat: String = LISTENING
    @Volatile private var joinAnswer: MockResponse = ok(JOINED)
    @Volatile private var joinAgain: MockResponse? = null

    private val server = MockWebServer().apply {
        dispatcher = object : Dispatcher() {
            override fun dispatch(request: RecordedRequest): MockResponse {
                requests += "${request.method} ${request.path}"
                bodies += request.body.readUtf8()
                return when (request.path) {
                    ListenAlongApi.JOIN -> joinAgain?.takeIf { requests.count { it.endsWith(ListenAlongApi.JOIN) } > 1 } ?: joinAnswer
                    ListenAlongApi.HEARTBEAT -> ok(heartbeats.poll() ?: lastHeartbeat)
                    ListenAlongApi.LEAVE -> ok("""{"left":"kitchen"}""")
                    "/api/music/now-playing" -> ok(
                        """[{"room_id":"kitchen","state":"play","elapsed_sec":12.0,
                            "song":{"title":"Roses","artist":"Outkast","duration_sec":200}}]""",
                    )
                    else -> ok("""{"ok":true}""")
                }
            }
        }
        start()
    }

    @Volatile private var base = server.url("/").toString().trimEnd('/')
    private val api = HttpListenAlongApi(ApiClient({ base }))
    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.Default)
    private val engine = FakeEngine()
    private var handOvers = 0
    private val notices = CopyOnWriteArrayList<String>()

    private val listen = ListenAlong(
        api = api,
        deviceId = { "phone-1234" },
        scope = scope,
        engine = engine,
        host = object : ListenAlong.Host { override fun handOver() { handOvers++ } },
        heartbeatMs = { 60L },
        nowPlayingMs = 50L,
        reconnectMs = listOf(30L, 60L),
        log = {},
    ).also { l -> scope.launch { l.notices.collect { notices += it } } }

    @After fun tearDown() {
        scope.cancel()
        server.shutdown()
    }

    private fun until(what: String, timeoutMs: Long = 5_000, ok: () -> Boolean) {
        val end = System.currentTimeMillis() + timeoutMs
        while (!ok()) {
            if (System.currentTimeMillis() > end) fail("timed out waiting for: $what (requests $requests, engine ${engine.calls})")
            Thread.sleep(5)
        }
    }

    private fun on() = listen.state.value as ListenState.On

    @Test fun joinPlaysTheStreamHeartbeatsAndLeaveStops() = runBlocking {
        assertNull(listen.join("kitchen"))
        assertEquals("the phone's own music stopped first", 1, handOvers)
        assertEquals(listOf("play $STREAM_A"), engine.calls.toList())
        assertEquals("kitchen", on().hostRoom)
        assertTrue(on().playing)
        val join = DomovoiJson.parseToJsonElement(bodies[requests.indexOf("POST ${ListenAlongApi.JOIN}")]).jsonObject
        assertEquals("kitchen", join["room_id"]!!.jsonPrimitive.content)
        assertEquals("phone-1234", join["device_id"]!!.jsonPrimitive.content)

        until("two heartbeats") { requests.count { it == "POST ${ListenAlongApi.HEARTBEAT}" } >= 2 }
        until("the bar has the song") { on().title == "Roses" }
        assertEquals("Outkast", on().artist)

        listen.leave()
        assertEquals(ListenState.Off, listen.state.value)
        assertEquals("stop", engine.calls.last())
        until("leave sent") { "POST ${ListenAlongApi.LEAVE}" in requests }
        val beats = requests.count { it == "POST ${ListenAlongApi.HEARTBEAT}" }
        Thread.sleep(300)
        assertEquals("heartbeats after leaving", beats, requests.count { it == "POST ${ListenAlongApi.HEARTBEAT}" })
    }

    @Test fun aNewStreamUrlOnAHeartbeatIsAHandOff() = runBlocking {
        heartbeats += LISTENING
        lastHeartbeat = """{"listening":true,"room_id":"kitchen","host_room":"den","stream_url":"$STREAM_B","state":"play","heartbeat_sec":15}"""
        listen.join("kitchen")
        until("switched") { engine.calls.contains("play $STREAM_B") }
        assertEquals("den", on().hostRoom)
        assertEquals("kitchen", on().room)
        assertEquals(1, engine.calls.count { it == "play $STREAM_B" })
    }

    @Test fun theHouseStoppingTheMusicStopsThePhoneAndSaysSo() = runBlocking {
        lastHeartbeat = """{"listening":false,"reason":"stopped","message":"The music in Kitchen stopped."}"""
        listen.join("kitchen")
        until("off") { listen.state.value == ListenState.Off }
        assertEquals("stop", engine.calls.last())
        until("said") { notices.isNotEmpty() }
        assertEquals(listOf("The music in Kitchen stopped."), notices.toList())
        // Ended: no re-join (only not_listening re-joins).
        assertEquals(1, requests.count { it == "POST ${ListenAlongApi.JOIN}" })
    }

    @Test fun notListeningRejoinsSilentlyOnce() = runBlocking {
        lastHeartbeat = """{"listening":false,"reason":"not_listening","message":"This phone isn't listening along any more."}"""
        listen.join("kitchen")
        until("re-joined") { requests.count { it == "POST ${ListenAlongApi.JOIN}" } == 2 }
        // The second not_listening: no second re-join; it stops and says so.
        until("off") { listen.state.value == ListenState.Off }
        assertEquals(2, requests.count { it == "POST ${ListenAlongApi.JOIN}" })
        until("said") { notices.isNotEmpty() }
        assertEquals(listOf("This phone isn't listening along any more."), notices.toList())
    }

    @Test fun notListeningWhenTheRoomNoLongerPlaysStopsWithTheMessage() = runBlocking {
        lastHeartbeat = """{"listening":false,"reason":"not_listening","message":"This phone isn't listening along any more."}"""
        joinAgain = refusal(409, "nothing_playing", "Nothing is playing in Kitchen.")
        listen.join("kitchen")
        until("off") { listen.state.value == ListenState.Off }
        until("said") { notices.isNotEmpty() }
        assertEquals(listOf("This phone isn't listening along any more."), notices.toList())
    }

    @Test fun aRefusedJoinSaysTheHousesSentenceAndPlaysNothing() = runBlocking {
        for ((status, code, sentence) in listOf(
            Triple(409, "nothing_playing", "Nothing is playing in Kitchen."),
            Triple(409, "too_many_listeners", "Too many phones are listening along already."),
            Triple(404, "no_such_room", "That room isn't in this house."),
            Triple(400, "bad_device", "This phone's id isn't one Domovoi can use."),
        )) {
            joinAnswer = refusal(status, code, sentence)
            assertEquals(sentence, listen.join("kitchen"))
            assertEquals(ListenState.Off, listen.state.value)
        }
        assertTrue(engine.calls.isEmpty())
        assertEquals(0, handOvers)
        // No sentence from the house: a plain line, never the status.
        joinAnswer = MockResponse().setResponseCode(500).setBody("oops")
        assertEquals("Couldn't listen along in kitchen.", listen.join("kitchen"))
    }

    @Test fun theRefusalCodeIsReadNotTheText() = runBlocking {
        joinAnswer = refusal(409, "nothing_playing", "Nothing is playing in Kitchen.")
        try {
            api.join("kitchen", "phone-1234")
            fail("refused")
        } catch (e: ListenRefused) {
            assertEquals(ListenAlongApi.NOTHING_PLAYING, e.code)
            assertEquals(409, e.status)
        }
    }

    @Test fun aRotatedTokenOnAHeartbeatEndsIt() = runBlocking {
        listen.join("kitchen")
        server.dispatcher = object : Dispatcher() {
            override fun dispatch(request: RecordedRequest): MockResponse =
                if (request.path == ListenAlongApi.HEARTBEAT) MockResponse().setResponseCode(401).setBody("""{"detail":"This phone needs the household token again."}""")
                else ok("[]")
        }
        until("off") { listen.state.value == ListenState.Off }
        until("said") { notices.isNotEmpty() }
        assertEquals("This phone needs the household token again.", notices.single())
    }

    @Test fun aDroppedStreamIsOpenedAgain() = runBlocking {
        listen.join("kitchen")
        engine.events!!.onDropped()
        assertTrue(on().reconnecting)
        until("opened again") { engine.calls.count { it == "play $STREAM_A" } >= 2 }
        engine.events!!.onPlaying()
        assertFalse(on().reconnecting)
    }

    @Test fun thePhonesOwnMusicStartingLeaves() = runBlocking {
        listen.join("kitchen")
        listen.ownPlaybackStarted()
        assertEquals(ListenState.Off, listen.state.value)
        until("leave sent") { "POST ${ListenAlongApi.LEAVE}" in requests }
        // Not listening: nothing to leave.
        val before = requests.size
        listen.ownPlaybackStarted()
        Thread.sleep(100)
        assertEquals(before, requests.size)
    }

    @Test fun controlsGoToTheHostRoom() = runBlocking {
        lastHeartbeat = """{"listening":true,"room_id":"kitchen","host_room":"den","stream_url":"$STREAM_A","state":"play","heartbeat_sec":15}"""
        listen.join("kitchen")
        until("host is den") { on().hostRoom == "den" }
        assertNull(listen.control("pause"))
        assertEquals("pause", on().state)
        assertNull(listen.control("skip"))
        assertTrue(requests.toString(), "POST /api/music/pause/den" in requests)
        assertTrue("POST /api/music/skip/den" in requests)
    }

    @Test fun afterAMoveToAnotherServerNothingGoesThere() = runBlocking {
        listen.join("kitchen")
        val other = MockWebServer().apply { start() }
        try {
            // The app now talks to another server: the heartbeats, the bar's
            // reads and the leave stay pinned to the house the music is on.
            base = other.url("/").toString().trimEnd('/')
            Thread.sleep(300)
            listen.leave()
            Thread.sleep(200)
            assertEquals("the other server heard something", 0, other.requestCount)
        } finally {
            other.shutdown()
        }
    }

    // ---- what shows -----------------------------------------------------------

    @Test fun joinShowsOnlyWhenItCanWork() {
        val playing = com.domovoi.app.ui.screens.music.NowPlayingRoom(roomId = "kitchen", state = "play", streamUrl = STREAM_A)
        val show = ::showsJoin
        assertTrue(show(playing, true, true, false))
        assertTrue(show(playing.copy(state = "pause"), true, true, false))
        assertFalse("stopped", show(playing.copy(state = "stop"), true, true, false))
        assertFalse("no stream", show(playing.copy(streamUrl = null), true, true, false))
        assertFalse("away", show(playing, false, true, false))
        assertFalse("a guest", show(playing, true, false, false))
        assertFalse("a room itself", show(playing, true, true, true))
    }

    @Test fun theListenersLineIsTheWebsWords() {
        val line = ::listenersLine
        assertNull(line(emptyList()))
        assertEquals("Sam's phone is listening along", line(listOf(ListenerRow("a", "Sam's phone"))))
        assertEquals("Sam's phone and A phone are listening along", line(listOf(ListenerRow("a", "Sam's phone"), ListenerRow("b", null))))
        assertEquals("Sam's phone and 2 more are listening along", line(listOf(ListenerRow("a", "Sam's phone"), ListenerRow("b"), ListenerRow("c"))))
        assertEquals("Listening along with kitchen", ListenText.bar("kitchen"))
    }

    /** The lock screen while listening: play/pause, next, previous and stop
     *  (Leave); nothing that seeks a live stream, nothing that chooses what
     *  plays (A6-01). */
    @Test fun theNotificationOffersTheBarsControlsOnly() {
        val c = ListenAlongPlayer.COMMANDS
        val p = androidx.media3.common.Player::class.java
        for (name in listOf("COMMAND_PLAY_PAUSE", "COMMAND_SEEK_TO_NEXT", "COMMAND_SEEK_TO_PREVIOUS", "COMMAND_STOP")) {
            assertTrue(name, p.getField(name).getInt(null) in c)
        }
        for (name in listOf("COMMAND_SEEK_IN_CURRENT_MEDIA_ITEM", "COMMAND_SEEK_BACK", "COMMAND_SEEK_FORWARD", "COMMAND_SET_MEDIA_ITEM", "COMMAND_CHANGE_MEDIA_ITEMS")) {
            assertFalse(name, p.getField(name).getInt(null) in c)
        }
        assertTrue(c.none { it in com.domovoi.app.player.SessionAccess.MEDIA_ITEM_COMMANDS })
    }

    private class FakeEngine : ListenEngine {
        val calls = CopyOnWriteArrayList<String>()
        override var events: ListenEngine.Events? = null
        override fun play(url: String) { calls += "play $url" }
        override fun stop() { calls += "stop" }
    }

    private companion object {
        const val STREAM_A = "http://192.168.1.20:8051"
        const val STREAM_B = "http://192.168.1.20:8052"
        const val JOINED = """{"room_id":"kitchen","host_room":"kitchen","stream_url":"$STREAM_A","state":"play","group":null,
            "listeners":[{"device_id":"phone-1234","name":"Sam's phone"}],"heartbeat_sec":15}"""
        const val LISTENING = """{"listening":true,"room_id":"kitchen","host_room":"kitchen","stream_url":"$STREAM_A","state":"play","heartbeat_sec":15}"""

        fun ok(body: String) = MockResponse().setBody(body).setHeader("Content-Type", "application/json")
        fun refusal(status: Int, code: String, message: String) =
            MockResponse().setResponseCode(status).setBody("""{"detail":{"code":"$code","message":"$message"}}""")
    }
}
