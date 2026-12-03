// meetbot-sysaudio: captures everything the Mac plays (system audio) with ScreenCaptureKit and writes it to stdout
// as interleaved signed 16-bit little-endian PCM. The desktop recorder reads it like any other audio source.
//
//   meetbot-sysaudio [--rate 48000] [--channels 2]
//
// Needs macOS 13 or later and the "Screen & System Audio Recording" permission (macOS asks the first time).
// Exit codes: 3 = permission not granted, 4 = macOS too old, 1 = anything else. Messages go to stderr.

import AVFoundation
import CoreMedia
import Foundation
import ScreenCaptureKit

setvbuf(stdout, nil, _IOFBF, 0)

var rate = 48000
var channels = 2
var arguments = Array(CommandLine.arguments.dropFirst())
while !arguments.isEmpty {
    let option = arguments.removeFirst()
    if option == "--rate", let value = arguments.first, let number = Int(value) {
        rate = number
        arguments.removeFirst()
    } else if option == "--channels", let value = arguments.first, let number = Int(value) {
        channels = max(1, min(2, number))
        arguments.removeFirst()
    }
}

func fail(_ message: String, code: Int32) -> Never {
    FileHandle.standardError.write(Data((message + "\n").utf8))
    exit(code)
}

@available(macOS 13.0, *)
final class Tap: NSObject, SCStreamOutput, SCStreamDelegate {
    private let channels: Int

    init(channels: Int) {
        self.channels = channels
    }

    func stream(_ stream: SCStream, didOutputSampleBuffer sampleBuffer: CMSampleBuffer, of type: SCStreamOutputType) {
        guard type == .audio, CMSampleBufferIsValid(sampleBuffer), CMSampleBufferGetNumSamples(sampleBuffer) > 0 else { return }
        guard let formatDescription = CMSampleBufferGetFormatDescription(sampleBuffer),
              let asbd = CMAudioFormatDescriptionGetStreamBasicDescription(formatDescription)?.pointee else { return }

        var sizeNeeded = 0
        var status = CMSampleBufferGetAudioBufferListWithRetainedBlockBuffer(
            sampleBuffer, bufferListSizeNeededOut: &sizeNeeded, bufferListOut: nil, bufferListSize: 0,
            blockBufferAllocator: nil, blockBufferMemoryAllocator: nil, flags: 0, blockBufferOut: nil)
        guard status == noErr, sizeNeeded > 0 else { return }

        let raw = UnsafeMutableRawPointer.allocate(byteCount: sizeNeeded, alignment: MemoryLayout<AudioBufferList>.alignment)
        defer { raw.deallocate() }
        let list = raw.bindMemory(to: AudioBufferList.self, capacity: 1)
        var blockBuffer: CMBlockBuffer?
        status = CMSampleBufferGetAudioBufferListWithRetainedBlockBuffer(
            sampleBuffer, bufferListSizeNeededOut: nil, bufferListOut: list, bufferListSize: sizeNeeded,
            blockBufferAllocator: nil, blockBufferMemoryAllocator: nil,
            flags: kCMSampleBufferFlag_AudioBufferList_Assure16ByteAlignment, blockBufferOut: &blockBuffer)
        guard status == noErr else { return }

        let buffers = UnsafeMutableAudioBufferListPointer(list)
        let frames = CMSampleBufferGetNumSamples(sampleBuffer)
        let isFloat = (asbd.mFormatFlags & kAudioFormatFlagIsFloat) != 0
        let isPlanar = (asbd.mFormatFlags & kAudioFormatFlagIsNonInterleaved) != 0
        let inputChannels = max(1, Int(asbd.mChannelsPerFrame))

        // One sample (channel `c`, frame `i`) as a Float in -1...1, whatever the layout of the incoming buffer is.
        func sample(_ c: Int, _ i: Int) -> Float {
            let channel = min(c, inputChannels - 1)
            let buffer = isPlanar ? buffers[min(channel, buffers.count - 1)] : buffers[0]
            guard let data = buffer.mData else { return 0 }
            let index = isPlanar ? i : i * inputChannels + channel
            if isFloat {
                return data.assumingMemoryBound(to: Float.self)[index]
            }
            return Float(data.assumingMemoryBound(to: Int16.self)[index]) / 32768
        }

        var pcm = [Int16](repeating: 0, count: frames * channels)
        for i in 0..<frames {
            for c in 0..<channels {
                pcm[i * channels + c] = Int16(max(-1, min(1, sample(c, i))) * 32767)
            }
        }
        pcm.withUnsafeBytes { bytes in
            _ = fwrite(bytes.baseAddress, 1, bytes.count, stdout)
        }
        fflush(stdout)
    }

    func stream(_ stream: SCStream, didStopWithError error: Error) {
        fail("capture stopped: \(error.localizedDescription)", code: 1)
    }
}

@available(macOS 13.0, *)
var keepAlive: [AnyObject] = []

@available(macOS 13.0, *)
func startCapture() async {
    do {
        let content = try await SCShareableContent.excludingDesktopWindows(false, onScreenWindowsOnly: true)
        guard let display = content.displays.first else { fail("no display found", code: 1) }
        let filter = SCContentFilter(display: display, excludingApplications: [], exceptingWindows: [])
        let configuration = SCStreamConfiguration()
        configuration.capturesAudio = true
        configuration.sampleRate = rate
        configuration.channelCount = channels
        configuration.excludesCurrentProcessAudio = true
        // Only the sound is wanted: keep the (unused) picture as small and rare as possible.
        configuration.width = 2
        configuration.height = 2
        configuration.minimumFrameInterval = CMTime(value: 1, timescale: 1)

        let tap = Tap(channels: channels)
        let stream = SCStream(filter: filter, configuration: configuration, delegate: tap)
        try stream.addStreamOutput(tap, type: .audio, sampleHandlerQueue: DispatchQueue(label: "meetbot.sysaudio"))
        try await stream.startCapture()
        keepAlive = [tap, stream]
    } catch {
        let nsError = error as NSError
        // -3801: the user has not allowed screen / system audio recording for this program
        if nsError.domain == "com.apple.ScreenCaptureKit.SCStreamErrorDomain" && nsError.code == -3801 {
            fail("screen and system audio recording is not allowed for this program", code: 3)
        }
        fail("could not start capture: \(nsError.domain) \(nsError.code) \(nsError.localizedDescription)", code: 1)
    }
}

if #available(macOS 13.0, *) {
    Task { await startCapture() }
    dispatchMain()
} else {
    fail("macOS 13 or later is required", code: 4)
}
