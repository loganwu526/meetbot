// meetbot-micusers: which programs are recording from a microphone (an input device) right now?
//
//   meetbot-micusers [--ignore PID]...
//
// Prints one line per program: "<pid>\t<bundle id>". The recorder uses it to notice that a meeting program has let
// go of the microphone (the meeting window was closed). Programs given with --ignore (the recorder itself) are left out.
//
// Needs macOS 14.2 or later (per-process audio objects in CoreAudio). Exit codes: 4 = not available on this macOS,
// 1 = anything else. Messages go to stderr. No permission is needed to ask this.

import CoreAudio
import Foundation

var ignored = Set<Int32>()
var arguments = Array(CommandLine.arguments.dropFirst())
while !arguments.isEmpty {
    let option = arguments.removeFirst()
    if option == "--ignore", let value = arguments.first, let pid = Int32(value) {
        ignored.insert(pid)
        arguments.removeFirst()
    }
}

func fail(_ message: String, code: Int32) -> Never {
    FileHandle.standardError.write(Data((message + "\n").utf8))
    exit(code)
}

@available(macOS 14.2, *)
func readUInt32(_ object: AudioObjectID, _ selector: AudioObjectPropertySelector) -> UInt32? {
    var address = AudioObjectPropertyAddress(mSelector: selector, mScope: kAudioObjectPropertyScopeGlobal, mElement: kAudioObjectPropertyElementMain)
    var value: UInt32 = 0
    var size = UInt32(MemoryLayout<UInt32>.size)
    let status = AudioObjectGetPropertyData(object, &address, 0, nil, &size, &value)
    return status == noErr ? value : nil
}

@available(macOS 14.2, *)
func readString(_ object: AudioObjectID, _ selector: AudioObjectPropertySelector) -> String? {
    var address = AudioObjectPropertyAddress(mSelector: selector, mScope: kAudioObjectPropertyScopeGlobal, mElement: kAudioObjectPropertyElementMain)
    var value: CFString? = nil
    var size = UInt32(MemoryLayout<CFString?>.size)
    let status = withUnsafeMutablePointer(to: &value) { pointer in
        AudioObjectGetPropertyData(object, &address, 0, nil, &size, pointer)
    }
    guard status == noErr, let string = value else { return nil }
    return string as String
}

@available(macOS 14.2, *)
func listProcessObjects() -> [AudioObjectID] {
    var address = AudioObjectPropertyAddress(mSelector: kAudioHardwarePropertyProcessObjectList, mScope: kAudioObjectPropertyScopeGlobal, mElement: kAudioObjectPropertyElementMain)
    var size: UInt32 = 0
    guard AudioObjectGetPropertyDataSize(AudioObjectID(kAudioObjectSystemObject), &address, 0, nil, &size) == noErr, size > 0 else { return [] }
    var objects = [AudioObjectID](repeating: 0, count: Int(size) / MemoryLayout<AudioObjectID>.size)
    guard AudioObjectGetPropertyData(AudioObjectID(kAudioObjectSystemObject), &address, 0, nil, &size, &objects) == noErr else { return [] }
    return objects
}

if #available(macOS 14.2, *) {
    for object in listProcessObjects() {
        guard let running = readUInt32(object, kAudioProcessPropertyIsRunningInput), running != 0 else { continue }
        let pid = Int32(bitPattern: readUInt32(object, kAudioProcessPropertyPID) ?? 0)
        if ignored.contains(pid) { continue }
        let bundle = readString(object, kAudioProcessPropertyBundleID) ?? "pid-\(pid)"
        print("\(pid)\t\(bundle)")
    }
} else {
    fail("macOS 14.2 or later is required", code: 4)
}
