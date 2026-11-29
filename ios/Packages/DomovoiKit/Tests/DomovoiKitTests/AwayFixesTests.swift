import XCTest
@testable import DomovoiKit

// Away chat, batch 2 (core-0078 B1-B3 and should-fix, core-0086/0092/0094/
// 0098-0104): each item's tests, in the brief's order.

private let home = "http://192.168.1.20:6369"

final class AwayCalls: @unchecked Sendable {
    let lock = NSLock()
    var seen: [String] = []
    var answers: [String: Result<Data, DomovoiError>] = [:]

    func call(_ m: String, _ p: String) throws(DomovoiError) -> Data {
        lock.lock(); defer { lock.unlock() }
        seen.append("\(m) \(p)")
        return try (answers["\(m) \(p)"] ?? .success(Data("{}".utf8))).get()
    }

    func answer(_ key: String, _ json: String) {
        lock.lock(); answers[key] = .success(Data(json.utf8)); lock.unlock()
    }
}

@MainActor
func awayModel(_ house: FakeAwayHouse, keys: AwayKeyStore = AwayKeyStore(), calls: AwayCalls = AwayCalls(),
               stopDelay: Double = 0.05, readyRetry: Double = 0.02,
               directories: AwayTorDirectories? = nil) -> (AwayModel, FakeAwayTransport) {
    let transport = FakeAwayTransport(house: house)
    let api = AwayEnrolApi(deviceID: { "ios-1" }) { m, p, _, _ throws(DomovoiError) in try calls.call(m, p) }
    let m = AwayModel(keys: keys, api: api, transport: transport, version: "1.5.0", server: { home },
                      stopDelay: stopDelay, directories: directories, readyRetry: readyRetry)
    return (m, transport)
}

func enrolAnswer(_ house: FakeAwayHouse, state: String?) -> String {
    let s = state.map { "\"\($0)\"" } ?? "null"
    return """
    {"onion":"\(String(repeating: "e", count: 56)).onion","port":80,"house_noise_pub":"\(AwayKeyCodec.base64url(house.key.publicKey))","proto":1,"state":\(s)}
    """
}

// MARK: - B1: any state but "ready" is getting ready

@MainActor
final class AwayReadyStateTests: XCTestCase {

    func testAnythingButReadyIsGettingReadyAndNilIsNoAnswer() {
        XCTAssertTrue(AwayStatus(house: "on", enrolled: true, state: "starting").gettingReady)
        XCTAssertTrue(AwayStatus(house: "on", enrolled: true, state: "publishing").gettingReady)
        XCTAssertTrue(AwayStatus(house: "on", enrolled: true, state: "warming_up").gettingReady, "unknown is starting")
        XCTAssertFalse(AwayStatus(house: "on", enrolled: true, state: "ready").gettingReady)
        XCTAssertFalse(AwayStatus(house: "on", enrolled: true, state: nil).gettingReady)
        XCTAssertEqual(AwayStrings.gettingReady, "Your house is getting ready. This can take a minute or two.")
    }

    func testTurningOnKeepsTheEnrolAnswersState() async {
        let house = FakeAwayHouse()
        let calls = AwayCalls()
        calls.answer("POST /api/away/enroll", enrolAnswer(house, state: "publishing"))
        let keys = AwayKeyStore()
        let (m, _) = awayModel(house, keys: keys, calls: calls)
        await m.turnOn()
        XCTAssertTrue(m.enrolled)
        XCTAssertEqual(m.status?.state, "publishing", "the enrol answer's state is kept")
        XCTAssertEqual(m.line, AwayStrings.gettingReady)
        XCTAssertTrue(keys.gettingReady(home))
    }

    func testReadyAtEnrolSaysNothing() async {
        let house = FakeAwayHouse()
        let calls = AwayCalls()
        calls.answer("POST /api/away/enroll", enrolAnswer(house, state: "ready"))
        let keys = AwayKeyStore()
        let (m, _) = awayModel(house, keys: keys, calls: calls)
        await m.turnOn()
        XCTAssertNil(m.line)
        XCTAssertFalse(keys.gettingReady(home))
    }

    func testSettingsSaysGettingReadyForPublishingAndAnUnknownState() async {
        let house = FakeAwayHouse()
        let keys = AwayKeyStore()
        keys.keep(await fakeEnrolment(house: house, server: home))
        let calls = AwayCalls()
        let (m, _) = awayModel(house, keys: keys, calls: calls)
        for state in ["starting", "publishing", "something_new"] {
            calls.answer("GET /api/away/status", #"{"house":"on","enrolled":true,"state":"\#(state)"}"#)
            await m.checkAtHome(force: true)
            XCTAssertEqual(m.line, AwayStrings.gettingReady, state)
        }
        calls.answer("GET /api/away/status", #"{"house":"on","enrolled":true,"state":"ready"}"#)
        await m.checkAtHome(force: true)
        XCTAssertNil(m.line)
        XCTAssertFalse(keys.gettingReady(home))
    }

    func testAwayWhileGettingReadyItSaysSoAndKeepsConnecting() async {
        let house = FakeAwayHouse()
        let keys = AwayKeyStore()
        keys.keep(await fakeEnrolment(house: house, server: home))
        keys.noteState("publishing", server: home)
        let (m, transport) = awayModel(house, keys: keys)
        transport.failOpens = 3
        let c = m.controller
        c.homeChanged(atHome: false)
        c.chatOpened()
        XCTAssertEqual(c.phase, .gettingReady)
        let ready = await awayEventually(5) { c.phase == .ready }
        XCTAssertTrue(ready, "kept connecting until the onion answered; phase \(c.phase)")
        XCTAssertEqual(transport.opens, 4)
        XCTAssertFalse(keys.gettingReady(home), "a connection that worked means ready")
    }

    func testNotGettingReadyAFailedConnectIsSaidOnce() async {
        let house = FakeAwayHouse()
        let keys = AwayKeyStore()
        keys.keep(await fakeEnrolment(house: house, server: home))
        let (m, transport) = awayModel(house, keys: keys)
        transport.failOpens = 1
        m.controller.homeChanged(atHome: false)
        m.controller.chatOpened()
        let failed = await awayEventually { m.controller.phase == .failed(AwayStrings.unreachable) }
        XCTAssertTrue(failed)
        try? await Task.sleep(for: .milliseconds(100))
        XCTAssertEqual(transport.opens, 1, "no retry loop when the house is ready")
    }
}

// MARK: - B3: start, open and stop of the engine are serialised

/// An engine whose start blocks until the test lets it go, and which notes
/// every call in order.
final class SlowEngine: AwayTorEngine, @unchecked Sendable {
    private let lock = NSLock()
    private var _log: [String] = []
    let release = DispatchSemaphore(value: 0)
    let started = DispatchSemaphore(value: 0)
    var blockStart = true
    var startResult: Int32 = 0

    var log: [String] { lock.lock(); defer { lock.unlock() }; return _log }
    private func note(_ s: String) { lock.lock(); _log.append(s); lock.unlock() }

    func start(stateDir: String, cacheDir: String, authDir: String) -> Int32 {
        note("start")
        started.signal()
        if blockStart { release.wait() }
        note("started")
        return startResult
    }

    func open(onion: String, port: Int32) -> Int32 {
        note("open")
        var fds: [Int32] = [0, 0]
        guard socketpair(AF_UNIX, SOCK_STREAM, 0, &fds) == 0 else { return -1 }
        return fds[0]
    }

    func stop() { note("stop") }
}

final class AwayEngineOrderTests: XCTestCase {

    private func dirs() -> AwayTorDirectories {
        AwayTorDirectories(root: FileManager.default.temporaryDirectory
            .appendingPathComponent("away-tor-\(UUID().uuidString)", isDirectory: true))
    }

    private let endpoint = AwayEndpoint(onion: String(repeating: "c", count: 56) + ".onion", port: 80)
    private let key = AwayClientAuthKey(privateKey: Data(count: 32))

    func testAStopDuringTheBootstrapIsNotLost() async throws {
        let engine = SlowEngine()
        let d = dirs()
        defer { try? FileManager.default.removeItem(at: d.root) }
        let transport = EngineAwayTransport(engine: engine, directories: d)
        let endpoint = endpoint, key = key
        let opening = Task { try await transport.open(endpoint, clientAuth: key) }
        await withCheckedContinuation { c in DispatchQueue.global().async { engine.started.wait(); c.resume() } }
        await transport.stop()
        XCTAssertEqual(engine.log, ["start", "stop"], "stopped at once, not after the bootstrap")
        engine.release.signal()
        do {
            _ = try await opening.value
            XCTFail("a start that was stopped opened a stream")
        } catch {
            XCTAssertEqual(error as? AwayTransportError, .unreachable("Tor was stopped while starting"))
        }
        XCTAssertEqual(engine.log, ["start", "stop", "started", "stop"],
                       "what the bootstrap started is stopped once it returns")
        // The next open starts Tor again.
        engine.blockStart = false
        let stream = try await transport.open(endpoint, clientAuth: key)
        await stream.close()
        XCTAssertEqual(engine.log.suffix(3), ["start", "started", "open"])
        await transport.stop()
    }

    func testTwoOpensAtOnceStartTorOnce() async throws {
        let engine = SlowEngine()
        let d = dirs()
        defer { try? FileManager.default.removeItem(at: d.root) }
        let transport = EngineAwayTransport(engine: engine, directories: d)
        let endpoint = endpoint, key = key
        let a = Task { try await transport.open(endpoint, clientAuth: key) }
        let b = Task { try await transport.open(endpoint, clientAuth: key) }
        await withCheckedContinuation { c in DispatchQueue.global().async { engine.started.wait(); c.resume() } }
        try await Task.sleep(for: .milliseconds(50))
        engine.release.signal()
        let s1 = try await a.value
        let s2 = try await b.value
        XCTAssertEqual(engine.log, ["start", "started", "open", "open"])
        await s1.close()
        await s2.close()
        await transport.stop()
    }

    func testAnyNonZeroStartIsAFailure() async {
        for code: Int32 in [1, -1, -6, 42] {
            let engine = SlowEngine()
            engine.blockStart = false
            engine.startResult = code
            let d = dirs()
            defer { try? FileManager.default.removeItem(at: d.root) }
            let transport = EngineAwayTransport(engine: engine, directories: d)
            do {
                _ = try await transport.open(endpoint, clientAuth: key)
                XCTFail("opened with start code \(code)")
            } catch {}
            XCTAssertFalse(engine.log.contains("open"), "\(code)")
            await transport.stop()
            XCTAssertFalse(engine.log.contains("stop"), "a failed start left nothing running")
        }
    }
}

/// A transport whose stop takes a while, noting the order of things.
final class OrderedTransport: AwayTransport, @unchecked Sendable {
    let house: FakeAwayHouse
    private let lock = NSLock()
    private var _log: [String] = []
    var log: [String] { lock.lock(); defer { lock.unlock() }; return _log }
    private func note(_ s: String) { lock.lock(); _log.append(s); lock.unlock() }

    init(house: FakeAwayHouse) { self.house = house }

    var available: Bool { true }

    func open(_ endpoint: AwayEndpoint, clientAuth: AwayClientAuthKey) async throws -> any AwayByteStream {
        note("open")
        let (phone, houseEnd) = AwayPipeEnd.pair()
        await house.serve(houseEnd)
        return phone
    }

    func stop() async {
        note("stop:begin")
        try? await Task.sleep(for: .milliseconds(150))
        note("stop:end")
    }
}

@MainActor
final class AwayControllerOrderTests: XCTestCase {

    func testBackgroundThenForegroundTheOldStopFinishesBeforeTheNewOpen() async {
        let house = FakeAwayHouse()
        let keys = AwayKeyStore()
        keys.keep(await fakeEnrolment(house: house, server: home))
        let transport = OrderedTransport(house: house)
        let c = AwayChatController(keys: keys, transport: transport, version: "1.5.0", server: { home },
                                   stopDelay: 0.05)
        c.homeChanged(atHome: false)
        c.chatOpened()
        let first = await awayEventually { c.phase == .ready }
        XCTAssertTrue(first)
        c.activeChanged(false)
        c.activeChanged(true)
        let second = await awayEventually { c.phase == .ready && transport.log.count >= 4 }
        XCTAssertTrue(second, "\(transport.log)")
        XCTAssertEqual(transport.log, ["open", "stop:begin", "stop:end", "open"],
                       "the old session's stop can't reach the engine after the new one's start")
        c.activeChanged(false)
    }
}
