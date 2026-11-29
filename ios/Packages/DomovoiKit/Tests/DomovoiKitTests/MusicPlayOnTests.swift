import Foundation
import XCTest
@testable import DomovoiKit

/// "Play on…" (core-0087/0088): when the button is drawn and what it says.
final class MusicPlayOnTests: XCTestCase {

    func testPlayOnIsOfferedWithRoomsAndACastableQueue() {
        let menu = MusicPlayOn.menu(castingTo: nil, mayCast: true, rooms: ["kitchen", "garage"])
        XCTAssertEqual("Play on…", menu?.label)
        XCTAssertEqual(["kitchen", "garage"], menu?.rooms)
        XCTAssertEqual(false, menu?.isCasting)
    }

    func testNoButtonWhenItCouldDoNothing() {
        XCTAssertNil(MusicPlayOn.menu(castingTo: nil, mayCast: true, rooms: []), "no rooms, or the house isn't answering")
        XCTAssertNil(MusicPlayOn.menu(castingTo: nil, mayCast: false, rooms: ["kitchen"]), "nothing a room can play")
        XCTAssertNil(MusicPlayOn.menu(castingTo: nil, mayCast: true, rooms: ["kitchen"], listeningAlong: true))
    }

    func testWhileCastingItNamesTheRoomAndOffersTheOthers() {
        let menu = MusicPlayOn.menu(castingTo: "dining room", mayCast: true, rooms: ["kitchen", "dining room"])
        XCTAssertEqual("Playing on dining room", menu?.label)
        XCTAssertEqual(["kitchen"], menu?.rooms)
        XCTAssertEqual(true, menu?.isCasting)
        // Still drawn with no rooms: "this phone" is the way back.
        XCTAssertEqual("Playing on kitchen", MusicPlayOn.menu(castingTo: "kitchen", mayCast: true, rooms: [])?.label)
    }

    func testAHouseNotAnsweringOffersNoRooms() {
        let rooms = [NowPlayingRoom(roomID: "kitchen"), NowPlayingRoom(roomID: "garage")]
        XCTAssertEqual(["kitchen", "garage"], MusicPlayOn.rooms(rooms, failed: false))
        XCTAssertEqual([], MusicPlayOn.rooms(rooms, failed: true))
        XCTAssertEqual([], MusicPlayOn.rooms(nil, failed: false))
    }
}
