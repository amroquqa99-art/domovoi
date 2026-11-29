import Foundation
import Observation

// ===========================================================================
// "Play on…" (1.5.0, core-0087/0088): the labelled cast control on every
// full player surface
// ===========================================================================
//
// The owner couldn't find how to send his phone's queue to a room: the cast
// control was an unlabelled icon in Music → Player's control row, and the
// mini player's sheet had none at all. Every full player surface now has one
// labelled button by the transport: "Play on…", or "Playing on <room>" while
// casting. It opens the rooms plus "this phone".
//
// **No misleading controls.** It is drawn only when it can do something:
// while casting (so the phone can be picked again), or when the queue holds
// something a room can play and the house answered with at least one room.
// A house that is not answering offers no rooms.

/// The words (the Android app and the web say the same).
public enum MusicPlayOnStrings {
    /// The button while this phone plays its own queue.
    public static let playOn = "Play on…"
    /// The button while the queue is cast to `room`.
    public static func playingOn(_ room: String) -> String { "Playing on \(room)" }
    /// The menu's first entry: this phone, the player's own speaker.
    public static let thisPhone = "this phone"
    /// VoiceOver's hint on the button.
    public static let hint = "Choose where this phone's queue plays"
}

/// What the "Play on…" button draws, or nil for no button.
public struct MusicPlayOnMenu: Equatable, Sendable {
    /// The button's words: ``MusicPlayOnStrings/playOn`` or
    /// ``MusicPlayOnStrings/playingOn(_:)``.
    public let label: String
    /// The room the queue plays in now, nil for this phone.
    public let castingTo: String?
    /// The rooms the menu offers, the house's order, without the one being
    /// cast to (picking it again would do nothing).
    public let rooms: [String]

    public var isCasting: Bool { castingTo != nil }
}

public enum MusicPlayOn {

    /// The button for a player in this state, or nil when there is nothing it
    /// could do.
    ///
    /// - Parameters:
    ///   - castingTo: the room the phone's queue is cast to, nil while it
    ///     plays here.
    ///   - mayCast: the queue holds something a room can play
    ///     (``MusicLocalQueueModel/mayCast``).
    ///   - rooms: the rooms the house reported, already empty when the house
    ///     is not answering (``PlayOnRooms/rooms``).
    ///   - listeningAlong: the phone is listening along to a room; its own
    ///     queue isn't playing, so there is nothing of its own to send.
    public static func menu(
        castingTo: String?,
        mayCast: Bool,
        rooms: [String],
        listeningAlong: Bool = false
    ) -> MusicPlayOnMenu? {
        if let room = castingTo {
            return MusicPlayOnMenu(
                label: MusicPlayOnStrings.playingOn(room),
                castingTo: room,
                rooms: mayCast ? rooms.filter { $0 != room } : []
            )
        }
        guard mayCast, !listeningAlong, !rooms.isEmpty else { return nil }
        return MusicPlayOnMenu(label: MusicPlayOnStrings.playOn, castingTo: nil, rooms: rooms)
    }

    /// The rooms a now-playing read offers: its rooms when the newest read
    /// answered, none while the house isn't answering (a stale list would
    /// offer rooms the phone cannot reach).
    public static func rooms(_ nowPlaying: [NowPlayingRoom]?, failed: Bool) -> [String] {
        guard !failed, let nowPlaying else { return [] }
        return MusicPage.castRooms(nowPlaying)
    }
}

/// The house's rooms for a player surface that has no Music page of its own
/// under it — the mini player's sheet. One `GET /api/music/now-playing` while
/// the sheet is up (and again on the house's push), nothing while it is not.
@MainActor
@Observable
public final class PlayOnRooms {

    public let nowPlaying: ApiRead<[NowPlayingRoom]>

    private let container: AppContainer
    private var eventSink: Int?

    public init(container: AppContainer) {
        self.container = container
        let client = container.client
        nowPlaying = ApiRead(in: container, eventTypes: MusicModel.nowPlayingEvents) {
            try await client.get("/api/music/now-playing", as: [NowPlayingRoom].self)
        }
    }

    /// The rooms to offer (``MusicPlayOn/rooms(_:failed:)``).
    public var rooms: [String] {
        MusicPlayOn.rooms(nowPlaying.data, failed: nowPlaying.error != nil)
    }

    /// The sheet is up.
    public func start() {
        if eventSink == nil {
            eventSink = container.onStateEvent { [weak self] event in
                Task { @MainActor in self?.nowPlaying.received(event) }
            }
        }
        nowPlaying.refresh()
    }

    /// The sheet is gone.
    public func stop() {
        if let eventSink {
            container.removeStateEventSink(eventSink)
            self.eventSink = nil
        }
        nowPlaying.stop()
    }
}
