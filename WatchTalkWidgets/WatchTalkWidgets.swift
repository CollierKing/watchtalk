import SwiftUI
import WidgetKit

// MARK: - WatchTalkWidgets

@main
struct WatchTalkWidgets: WidgetBundle {
    var body: some Widget {
        StartCallWidget()
    }
}

// MARK: - StartCallWidget

/// A complication and Smart Stack widget that opens the app on its Start
/// screen; it never starts a call (SPEC §4.6, owner decision 2026-12-03).
/// It shows no data, so its timeline is one entry that never changes. The
/// kind stays `StartCall` so complications already on a face keep working.
struct StartCallWidget: Widget {
    var body: some WidgetConfiguration {
        StaticConfiguration(kind: "StartCall", provider: StartCallProvider()) { _ in
            StartCallView()
                .containerBackground(.fill.tertiary, for: .widget)
        }
        .configurationDisplayName("WatchTalk")
        .description("Open WatchTalk.")
        // accessoryRectangular is the Smart Stack size; all four are complications.
        .supportedFamilies([.accessoryCircular, .accessoryCorner, .accessoryInline, .accessoryRectangular])
    }
}

// MARK: - StartCallProvider

struct StartCallProvider: TimelineProvider {
    struct Entry: TimelineEntry {
        let date: Date
    }

    func placeholder(in context: Context) -> Entry {
        Entry(date: .now)
    }

    func getSnapshot(in context: Context, completion: @escaping (Entry) -> Void) {
        completion(Entry(date: .now))
    }

    func getTimeline(in context: Context, completion: @escaping (Timeline<Entry>) -> Void) {
        completion(Timeline(entries: [Entry(date: .now)], policy: .never))
    }
}

// MARK: - StartCallView

struct StartCallView: View {
    @Environment(\.widgetFamily) private var family

    var body: some View {
        switch family {
        case .accessoryCorner:
            Image(systemName: "waveform")
                .font(.title2)
                .widgetLabel("WatchTalk")
        case .accessoryInline:
            Label("WatchTalk", systemImage: "waveform")
        case .accessoryRectangular:
            HStack {
                Image(systemName: "waveform.circle.fill")
                    .font(.title)
                    .widgetAccentable()
                VStack(alignment: .leading) {
                    Text("WatchTalk")
                        .font(.headline)
                        .widgetAccentable()
                    Text("Open")
                }
                Spacer(minLength: 0)
            }
        default:
            ZStack {
                AccessoryWidgetBackground()
                Image(systemName: "waveform")
                    .font(.title2)
                    .widgetAccentable()
            }
            .accessibilityLabel("Open WatchTalk")
        }
    }
}

// MARK: - Previews

#Preview("Rectangular", as: .accessoryRectangular) {
    StartCallWidget()
} timeline: {
    StartCallProvider.Entry(date: .now)
}

#Preview("Circular", as: .accessoryCircular) {
    StartCallWidget()
} timeline: {
    StartCallProvider.Entry(date: .now)
}
