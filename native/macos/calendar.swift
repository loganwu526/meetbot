// meetbot-calendar: the meetings in the Mac's Calendar app (everything it shows: Exchange / Outlook accounts, Google,
// iCloud ...), recurring meetings already expanded, as JSON on stdout.
//
//   meetbot-calendar --start <unix seconds> --end <unix seconds>
//
// Times come out as local wall-clock text ("2026-12-03T15:00:00"). The first time, macOS asks whether the program may
// read calendars. Exit codes: 3 = access to calendars not allowed, 1 = anything else. Messages go to stderr.

import EventKit
import Foundation

var startSeconds: Double = Date().timeIntervalSince1970
var endSeconds: Double = startSeconds + 7 * 24 * 3600
var arguments = Array(CommandLine.arguments.dropFirst())
while !arguments.isEmpty {
    let option = arguments.removeFirst()
    if option == "--start", let value = arguments.first, let number = Double(value) {
        startSeconds = number
        arguments.removeFirst()
    } else if option == "--end", let value = arguments.first, let number = Double(value) {
        endSeconds = number
        arguments.removeFirst()
    }
}

func fail(_ message: String, code: Int32) -> Never {
    FileHandle.standardError.write(Data((message + "\n").utf8))
    exit(code)
}

let store = EKEventStore()
let semaphore = DispatchSemaphore(value: 0)
var granted = false
if #available(macOS 14.0, *) {
    store.requestFullAccessToEvents { ok, _ in
        granted = ok
        semaphore.signal()
    }
} else {
    store.requestAccess(to: .event) { ok, _ in
        granted = ok
        semaphore.signal()
    }
}
semaphore.wait()
if !granted {
    fail("access to calendars is not allowed for this program", code: 3)
}

let formatter = DateFormatter()
formatter.locale = Locale(identifier: "en_US_POSIX")
formatter.timeZone = TimeZone.current
formatter.dateFormat = "yyyy-MM-dd'T'HH:mm:ss"

let predicate = store.predicateForEvents(withStart: Date(timeIntervalSince1970: startSeconds),
                                         end: Date(timeIntervalSince1970: endSeconds), calendars: nil)
var result: [[String: Any]] = []
for event in store.events(matching: predicate) {
    if event.isAllDay || event.status == .canceled { continue }
    // A meeting the user turned down is not one to record.
    if let attendees = event.attendees, attendees.contains(where: { $0.isCurrentUser && $0.participantStatus == .declined }) { continue }

    var organizerEmail = ""
    if let url = event.organizer?.url.absoluteString, url.lowercased().hasPrefix("mailto:") {
        organizerEmail = String(url.dropFirst("mailto:".count))
    }
    result.append([
        "uid": "\(event.calendarItemExternalIdentifier ?? event.eventIdentifier ?? "")",
        "title": event.title ?? "",
        "start": formatter.string(from: event.startDate),
        "end": formatter.string(from: event.endDate),
        "location": event.location ?? "",
        "notes": String((event.notes ?? "").prefix(50000)),
        "url": event.url?.absoluteString ?? "",
        "organizer_name": event.organizer?.name ?? "",
        "organizer_email": organizerEmail,
        "calendar": event.calendar?.title ?? "",
    ])
}

do {
    let data = try JSONSerialization.data(withJSONObject: result, options: [])
    FileHandle.standardOutput.write(data)
} catch {
    fail("could not write the result: \(error.localizedDescription)", code: 1)
}
