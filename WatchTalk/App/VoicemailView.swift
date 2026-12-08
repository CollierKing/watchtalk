import SwiftUI

// MARK: - VoicemailView

/// The voicemail screen (SPEC §6.14): plays on open, shows the whole
/// transcript scrolling along with the audio, and offers Call back and
/// Delete. Turning the Crown or swiping takes over the scrolling until the
/// next play.
struct VoicemailView: View {
    let model: VoicemailModel
    let onCallBack: @MainActor (String) -> Void

    @State private var position = ScrollPosition(edge: .top)
    @State private var contentHeight = 0.0
    @State private var viewportHeight = 0.0
    @State private var isDeleting = false

    /// Room below the transcript so its last lines scroll clear of the
    /// bottom bar's buttons.
    private static let bottomInset = 56.0

    var body: some View {
        VStack(spacing: 6) {
            if let voicemail = model.current {
                if voicemail.hasAudio {
                    playbackRow
                }
                transcript(voicemail)
                if let message = model.message {
                    Text(message)
                        .font(.caption2)
                        .foregroundStyle(.red)
                        .multilineTextAlignment(.center)
                }
            } else {
                Text("No voicemail")
                    .foregroundStyle(.secondary)
            }
        }
        .navigationTitle("Voicemail")
        .toolbar {
            if model.current != nil {
                ToolbarItemGroup(placement: .bottomBar) {
                    Button("Delete", systemImage: "trash", role: .destructive) {
                        isDeleting = true
                        Task {
                            await model.delete()
                            isDeleting = false
                        }
                    }
                    .disabled(isDeleting)
                    Spacer()
                    Button("Call back", systemImage: "phone.fill") {
                        if let id = model.callBack() { onCallBack(id) }
                    }
                    .tint(.green)
                }
            }
        }
        .onAppear { model.opened() }
        .onDisappear { model.closed() }
        // Follow playback while it runs.
        .task(id: model.isPlaying) {
            while model.isPlaying, !Task.isCancelled {
                if model.autoScrolls {
                    let y = AutoScroll.offset(
                        progress: model.progress, contentHeight: contentHeight, viewportHeight: viewportHeight,
                        bottomInset: Self.bottomInset
                    )
                    withAnimation(.linear(duration: 0.25)) { position.scrollTo(y: y) }
                }
                try? await Task.sleep(for: .milliseconds(250))
            }
        }
    }

    // MARK: - Parts

    private var playbackRow: some View {
        HStack(spacing: 8) {
            if model.isLoadingAudio {
                ProgressView()
                    .frame(width: 28, height: 28)
            } else {
                Button(model.isPlaying ? "Pause" : "Play", systemImage: model.isPlaying ? "pause.fill" : "play.fill") {
                    model.togglePlayback()
                }
                .labelStyle(.iconOnly)
                .buttonStyle(.borderless)
                .frame(width: 28, height: 28)
            }
            TimelineView(.periodic(from: .now, by: 0.25)) { _ in
                ProgressView(value: model.progress)
            }
            if let duration = model.duration {
                Text(Duration.seconds(duration.rounded()).formatted(.time(pattern: .minuteSecond)))
                    .font(.caption2.monospacedDigit())
                    .foregroundStyle(.secondary)
            }
        }
    }

    private func transcript(_ voicemail: Voicemail) -> some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 4) {
                if let createdAt = voicemail.createdAt {
                    Text(createdAt, format: .relative(presentation: .named))
                        .font(.caption2)
                        .foregroundStyle(.secondary)
                }
                Text(voicemail.transcript)
                    .frame(maxWidth: .infinity, alignment: .leading)
            }
            .padding(.bottom, Self.bottomInset)
        }
        .scrollPosition($position)
        .onScrollGeometryChange(for: [Double].self) { geometry in
            [geometry.contentSize.height, geometry.containerSize.height]
        } action: { _, sizes in
            contentHeight = sizes[0]
            viewportHeight = sizes[1]
        }
        .onScrollPhaseChange { _, phase in
            // The Crown or a swipe; the auto-scroll itself only animates.
            switch phase {
            case .tracking, .interacting, .decelerating: model.wearerScrolled()
            default: break
            }
        }
    }
}
