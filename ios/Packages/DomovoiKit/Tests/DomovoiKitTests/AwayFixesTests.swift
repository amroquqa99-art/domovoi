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
