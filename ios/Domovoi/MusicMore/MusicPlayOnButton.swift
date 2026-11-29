import DomovoiKit
import SwiftUI

/// "Play on…" — the labelled cast control on every full player surface
/// (1.5.0, core-0087/0088): Music's player tab and the mini player's sheet,
/// which are the same ``MusicPlayerTabView``.
///
/// It reads "Play on…", or "Playing on <room>" while the phone's queue plays
/// in a room, and opens "this phone" plus the rooms. Absent when it could do
/// nothing (``MusicPlayOn/menu(castingTo:mayCast:rooms:listeningAlong:)``):
/// no room to offer, a house that isn't answering, a queue no room can play.
struct MusicPlayOnButton: View {

    let player: MusicLocalQueueModel
    let rooms: [String]
    var listeningAlong = false

    static let identifier = "music.playOn"

    var body: some View {
        if let menu = MusicPlayOn.menu(
            castingTo: player.castingTo,
            mayCast: player.mayCast,
            rooms: rooms,
            listeningAlong: listeningAlong
        ) {
            Menu {
                Button {
                    guard menu.isCasting else { return }
                    Task { @MainActor in
                        guard let engine = player.engine else { return }
                        _ = await engine.playHere()
                    }
                } label: {
                    if menu.isCasting {
                        Label(MusicPlayOnStrings.thisPhone, systemImage: "iphone")
                    } else {
                        Label(MusicPlayOnStrings.thisPhone, systemImage: "checkmark")
                    }
                }
                if let here = menu.castingTo {
                    Button {} label: { Label(here, systemImage: "checkmark") }
                        .disabled(true)
                }
                ForEach(menu.rooms, id: \.self) { room in
                    Button(room) { player.cast(to: room) }
                }
            } label: {
                HStack(spacing: 8) {
                    Image(systemName: menu.isCasting ? "hifispeaker.fill" : "airplayaudio")
                        .accessibilityHidden(true)
                    Text(menu.label)
                        .font(.subheadline.weight(.semibold))
                        .fixedSize(horizontal: false, vertical: true)
                }
                .padding(.horizontal, 14)
                .frame(minHeight: 44)
                .contentShape(Capsule())
                .background(
                    menu.isCasting ? Color.brand.opacity(0.15) : Color(.secondarySystemBackground),
                    in: Capsule()
                )
            }
            .buttonStyle(.plain)
            .foregroundStyle(Color.brandInk)
            .accessibilityLabel(menu.label)
            .accessibilityHint(MusicPlayOnStrings.hint)
            .accessibilityIdentifier(Self.identifier)
        }
    }
}
