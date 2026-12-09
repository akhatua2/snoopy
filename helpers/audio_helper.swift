// audio_helper.swift — records the microphone and the Mac's own sound.
//
// macOS asks for the microphone (and for "system audio recording") on behalf
// of an app bundle that says why, so this runs as AudioHelper.app. The menu
// bar starts it once and it waits in the background holding nothing: the
// audio engine and the system-sound tap are made when a recording starts and
// let go when it stops, so waiting costs no CPU:
//
//   open -g -a AudioHelper.app --args serve /path/to/audio [<day>/<stem>]
//   open -g -n -a AudioHelper.app --args auth mic|sys   (only asks, then quits)
//
// (the optional last argument starts a recording right away, for when the
// first click is what launches it). Each recording is two files, so your
// voice and everyone else's stay apart for transcription later:
//   <day>/<stem>-mic.m4a   the microphone (you, and the room), with the
//                          laptop's own sound taken out and the volume
//                          leveled; until that finishes, just after a stop,
//                          it is <stem>-mic-raw.m4a
//   <day>/<stem>-sys.m4a   what the Mac plays (the other side of a call)
// and, when it stops, <day>/<stem>.json:
//   {"start": …, "end": …, "mic": "<stem>-mic.m4a" | null,
//    "sys": "<stem>-sys.m4a" | null, "echo_removed": true | false,
//    "status": "ok" | "abandoned"}
//
// Talks to the menu bar with distributed notifications only:
//   listens com.snoopy.audio.start   object "<day>/<stem>": start recording
//   listens com.snoopy.audio.stop    finish the files, keep waiting
//   listens com.snoopy.audio.ping    the menu bar is alive; without a ping for
//                                    a minute it stops and quits, so a crash
//                                    never leaves the microphone on
//   posts   com.snoopy.audio.state   "recording" once audio really arrives,
//                                    then "stopped" | "denied"
//   posts   com.snoopy.audio.level   object "<0..1>" about 24 times a second
//
// System sound uses a Core Audio process tap (macOS 14.2+). If that isn't
// allowed or available, it records the microphone alone.
//
//   audio_helper level in.m4a out.m4a   levels an existing file (tests, old clips)
//   audio_helper clean mic.m4a sys.m4a <shift samples> out.m4a
//                                       our own echo removal and leveling: the
//                                       fallback when helpers/audio_finish
//                                       (WebRTC) is missing
//
// Build, signed with the same Apple Development identity as Snoopy.app so
// macOS keeps the microphone permission across rebuilds (an ad-hoc "-"
// signature changes every build and makes it ask again):
//   swiftc -O audio_helper.swift -o AudioHelper.app/Contents/MacOS/audio_helper
//   codesign --force -s "$(security find-identity -v -p codesigning | \
//       awk '/Apple Development/ {print $2; exit}')" AudioHelper.app

import AVFoundation
import AudioToolbox
import CoreAudio
import Accelerate
import Foundation

func log(_ msg: String) {
    FileHandle.standardError.write("audio_helper: \(msg)\n".data(using: .utf8)!)
}

let center = DistributedNotificationCenter.default()
func post(_ name: String, _ value: String) {
    center.postNotificationName(NSNotification.Name(name), object: value,
                                userInfo: nil, deliverImmediately: true)
}

// ── Levels ──────────────────────────────────────────────────────────────

/// Loudness of a buffer in 0..1 for the pill: RMS in dBFS, mapped from
/// `lo` (silence stays flat) to `hi` (loud). The mic is measured as it comes
/// in, before any leveling: a call playing through the speakers used to pull
/// the leveling down and leave your own voice barely moving the bars.
func level(_ buf: AVAudioPCMBuffer, lo: Float = -45, hi: Float = -12) -> Float {
    guard let ch = buf.floatChannelData, buf.frameLength > 0 else { return 0 }
    let n = Int(buf.frameLength)
    var sum: Float = 0
    let p = ch[0]
    let stride = buf.format.isInterleaved ? Int(buf.format.channelCount) : 1
    for i in 0..<n { let v = p[i * stride]; sum += v * v }
    let db = 10 * log10(max(sum / Float(n), 1e-10))
    return min(1, max(0, (db - lo) / (hi - lo)))
}

let levelLock = NSLock()
var micLevel: Float = 0
var micFrames = 0, sysFrames = 0
var micHost: UInt64 = 0, sysHost: UInt64 = 0
var sysHeard = false
var sysLevel: Float = 0

func aacFile(_ url: URL, _ fmt: AVAudioFormat) throws -> AVAudioFile {
    let settings: [String: Any] = [
        AVFormatIDKey: kAudioFormatMPEG4AAC,
        AVSampleRateKey: fmt.sampleRate,
        AVNumberOfChannelsKey: min(fmt.channelCount, 2),
        AVEncoderAudioQualityKey: AVAudioQuality.medium.rawValue,
    ]
    return try AVAudioFile(forWriting: url, settings: settings,
                           commonFormat: .pcmFormatFloat32, interleaved: fmt.isInterleaved)
}


// ── Leveling ────────────────────────────────────────────────────────────

/// Automatic gain for speech. A laptop mic records talking far too quietly
/// (around -47 dBFS) and a shout can clip, so each 10 ms block is measured
/// and the gain eases toward bringing speech to about -20 dBFS: down fast
/// when it gets loud, up slowly when it gets quiet, never more than +36 dB.
/// Blocks quieter than the noise gate keep the current gain, so silence and
/// room hiss are not pumped up. A soft limiter keeps every sample under
/// full scale.
struct AGC {
    var gain: Float = 4.0            // start at +12 dB; typical laptop speech needs more
    let target: Float = 0.1          // -20 dBFS RMS
    let gate: Float = 0.0008         // -62 dBFS: quieter than this is not speech
    let maxGain: Float = 63.0        // +36 dB, enough for a whisper
    let minGain: Float = 0.25        // -12 dB, for shouting into the mic

    /// `hold` keeps the gain where it is: while only the far side of a call
    /// is playing, the mic hears just leftover echo, which must not be raised.
    mutating func process(_ x: UnsafeMutablePointer<Float>, _ n: Int, sampleRate: Double,
                          hold: Bool = false) {
        let block = max(1, Int(sampleRate / 100))
        var i = 0
        while i < n {
            let m = min(block, n - i)
            var sum: Float = 0
            for k in 0..<m { let v = x[i + k]; sum += v * v }
            let rms = (sum / Float(m)).squareRoot()
            var next = gain
            if rms > gate && !hold {
                let want = min(maxGain, max(minGain, target / rms))
                // Loud: catch it within a few blocks. Quiet: rise over ~a second.
                let rate: Float = want < gain ? 0.35 : 0.012
                next = gain * powf(want / gain, rate)
            }
            for k in 0..<m {
                let g = gain + (next - gain) * Float(k + 1) / Float(m)
                let v = x[i + k] * g
                x[i + k] = abs(v) < 0.8 ? v : copysign(0.8 + 0.19 * tanhf((abs(v) - 0.8) / 0.19), v)
            }
            gain = next
            i += m
        }
    }
}



// ── Recording state ─────────────────────────────────────────────────────

struct Session {
    let dir: URL
    let stem: String
    let start: Double
}
var session: Session?
var hasMic = false
var hasSys = false
var announced = false
// The live level clock runs only while recording, so waiting wakes nothing.
var levelTimer: Timer?

// ── Microphone ──────────────────────────────────────────────────────────

// Made per recording: an engine kept open between recordings keeps Core Audio
// busy answering its device-format questions, even with the mic off.
var engine: AVAudioEngine?
var micFile: AVAudioFile?

func startMic(_ s: Session) -> Bool {
    let e = AVAudioEngine()
    let input = e.inputNode
    let hw = input.outputFormat(forBus: 0)
    guard hw.channelCount > 0, hw.sampleRate > 0 else { log("no mic input"); return false }
    // Record mono: aggregate inputs can hand over several channels.
    guard let mono = AVAudioFormat(commonFormat: .pcmFormatFloat32, sampleRate: hw.sampleRate,
                                   channels: 1, interleaved: false) else { return false }
    do {
        micFile = try aacFile(s.dir.appendingPathComponent("\(s.stem)-mic-raw.m4a"), mono)
    } catch {
        log("mic file failed: \(error)")
        return false
    }
    // The raw mic is saved as heard; echo removal and leveling run once the
    // recording stops.
    input.installTap(onBus: 0, bufferSize: 1024, format: hw) { buf, when in
        guard let one = AVAudioPCMBuffer(pcmFormat: mono, frameCapacity: buf.frameLength),
              let src = buf.floatChannelData, let dst = one.floatChannelData else { return }
        one.frameLength = buf.frameLength
        let step = buf.format.isInterleaved ? Int(buf.format.channelCount) : 1
        for i in 0..<Int(buf.frameLength) { dst[0][i] = src[0][i * step] }
        try? micFile?.write(from: one)
        // a laptop mic hears normal talk at about -40 dB, a quiet room at -60
        let l = level(one, lo: -58, hi: -26)
        levelLock.lock()
        if micFrames == 0 { micHost = when.hostTime }
        micFrames += Int(one.frameLength); micLevel = l
        levelLock.unlock()
    }
    do { try e.start() } catch {
        input.removeTap(onBus: 0)
        micFile = nil
        log("mic engine failed: \(error)")
        return false
    }
    engine = e
    return true
}

func stopMic() {
    engine?.inputNode.removeTap(onBus: 0)
    engine?.stop()
    engine = nil
    micFile = nil   // closing the file finishes it
}

// ── System sound (Core Audio process tap) ───────────────────────────────
// The tap and its private aggregate device are made when a recording starts
// and destroyed when it stops.

var tapID = AudioObjectID(kAudioObjectUnknown)
var aggID = AudioObjectID(kAudioObjectUnknown)
var tapFormat: AVAudioFormat?
var tapOutput: String?
var ioProc: AudioDeviceIOProcID?
var sysFile: AVAudioFile?
let sysQueue = DispatchQueue(label: "snoopy.audio.sys")

func defaultOutputUID() -> String? {
    var dev = AudioObjectID(kAudioObjectUnknown)
    var size = UInt32(MemoryLayout<AudioObjectID>.size)
    var addr = AudioObjectPropertyAddress(mSelector: kAudioHardwarePropertyDefaultSystemOutputDevice,
                                          mScope: kAudioObjectPropertyScopeGlobal,
                                          mElement: kAudioObjectPropertyElementMain)
    guard AudioObjectGetPropertyData(AudioObjectID(kAudioObjectSystemObject), &addr, 0, nil,
                                     &size, &dev) == noErr else { return nil }
    var uid: Unmanaged<CFString>?
    size = UInt32(MemoryLayout<Unmanaged<CFString>?>.size)
    addr.mSelector = kAudioDevicePropertyDeviceUID
    guard AudioObjectGetPropertyData(dev, &addr, 0, nil, &size, &uid) == noErr,
          let s = uid?.takeRetainedValue() else { return nil }
    return s as String
}

func makeTap() -> Bool {
    guard #available(macOS 14.2, *) else { return false }
    let desc = CATapDescription(stereoGlobalTapButExcludeProcesses: [])
    desc.uuid = UUID()
    desc.muteBehavior = .unmuted
    desc.isPrivate = true
    guard AudioHardwareCreateProcessTap(desc, &tapID) == noErr else { log("tap failed"); return false }
    var asbd = AudioStreamBasicDescription()
    var size = UInt32(MemoryLayout<AudioStreamBasicDescription>.size)
    var addr = AudioObjectPropertyAddress(mSelector: kAudioTapPropertyFormat,
                                          mScope: kAudioObjectPropertyScopeGlobal,
                                          mElement: kAudioObjectPropertyElementMain)
    guard AudioObjectGetPropertyData(tapID, &addr, 0, nil, &size, &asbd) == noErr,
          let fmt = AVAudioFormat(streamDescription: &asbd),
          let outUID = defaultOutputUID() else { log("tap format or output failed"); return false }
    let agg: [String: Any] = [
        kAudioAggregateDeviceNameKey: "Snoopy system audio",
        kAudioAggregateDeviceUIDKey: UUID().uuidString,
        kAudioAggregateDeviceMainSubDeviceKey: outUID,
        kAudioAggregateDeviceIsPrivateKey: true,
        kAudioAggregateDeviceIsStackedKey: false,
        kAudioAggregateDeviceTapAutoStartKey: true,
        kAudioAggregateDeviceSubDeviceListKey: [[kAudioSubDeviceUIDKey: outUID]],
        kAudioAggregateDeviceTapListKey: [[kAudioSubTapDriftCompensationKey: true,
                                           kAudioSubTapUIDKey: desc.uuid.uuidString]],
    ]
    guard AudioHardwareCreateAggregateDevice(agg as CFDictionary, &aggID) == noErr else {
        log("aggregate failed"); return false
    }
    tapFormat = fmt
    tapOutput = outUID
    return true
}

func destroyTap() {
    if aggID != kAudioObjectUnknown { AudioHardwareDestroyAggregateDevice(aggID) }
    if tapID != kAudioObjectUnknown, #available(macOS 14.2, *) { AudioHardwareDestroyProcessTap(tapID) }
    aggID = AudioObjectID(kAudioObjectUnknown)
    tapID = AudioObjectID(kAudioObjectUnknown)
    tapFormat = nil
    tapOutput = nil
}

func startSys(_ s: Session) -> Bool {
    // Headphones plugged in since: the tap follows the old output, rebuild.
    if tapFormat == nil || tapOutput != defaultOutputUID() {
        destroyTap()
        guard makeTap() else { return false }
    }
    guard let fmt = tapFormat else { return false }
    do {
        sysFile = try aacFile(s.dir.appendingPathComponent("\(s.stem)-sys.m4a"), fmt)
    } catch {
        log("sys file failed: \(error)")
        return false
    }
    let status = AudioDeviceCreateIOProcIDWithBlock(&ioProc, aggID, sysQueue) { _, inData, inTime, _, _ in
        guard let buf = AVAudioPCMBuffer(pcmFormat: fmt, bufferListNoCopy: inData,
                                         deallocator: nil) else { return }
        try? sysFile?.write(from: buf)
        let l = level(buf, lo: -45, hi: -10)
        levelLock.lock()
        if sysFrames == 0 { sysHost = inTime.pointee.mHostTime }
        sysFrames += Int(buf.frameLength); sysLevel = l
        if l > 0 { sysHeard = true }
        levelLock.unlock()
    }
    guard status == noErr, AudioDeviceStart(aggID, ioProc) == noErr else {
        log("sys start failed \(status)")
        sysQueue.sync { sysFile = nil }
        return false
    }
    return true
}

func stopSys() {
    if let p = ioProc {
        AudioDeviceStop(aggID, p)
        AudioDeviceDestroyIOProcID(aggID, p)
        ioProc = nil
    }
    sysQueue.sync { sysFile = nil }   // closing the file finishes it
}

// ── Start and stop ──────────────────────────────────────────────────────

var micAllowed = AVCaptureDevice.authorizationStatus(for: .audio) == .authorized

func startRecording(_ rel: String) {
    guard session == nil else { return }
    let parts = rel.split(separator: "/").map(String.init)
    guard parts.count == 2 else { log("bad name \(rel)"); return }
    let dir = root.appendingPathComponent(parts[0], isDirectory: true)
    try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
    let s = Session(dir: dir, stem: parts[1], start: Date().timeIntervalSince1970)
    session = s
    levelLock.lock()
    micFrames = 0; sysFrames = 0; micLevel = 0; sysLevel = 0
    micHost = 0; sysHost = 0; sysHeard = false
    levelLock.unlock()
    announced = false
    func go(_ allowed: Bool) {
        micAllowed = allowed
        hasMic = allowed && startMic(s)
        hasSys = startSys(s)
        log(String(format: "started in %.2fs mic %@ sys %@", Date().timeIntervalSince1970 - s.start,
                   hasMic ? "yes" : "no", hasSys ? "yes" : "no"))
        if !hasMic && !hasSys {
            session = nil
            post("com.snoopy.audio.state", "denied")
            return
        }
        levelTimer = Timer.scheduledTimer(withTimeInterval: 1.0 / 24.0, repeats: true) { _ in
            levelTick()
        }
    }
    if micAllowed || AVCaptureDevice.authorizationStatus(for: .audio) != .notDetermined {
        go(AVCaptureDevice.authorizationStatus(for: .audio) == .authorized)
    } else {
        AVCaptureDevice.requestAccess(for: .audio) { ok in DispatchQueue.main.async { go(ok) } }
    }
}

func levelTick() {
    guard session != nil else { return }
    levelLock.lock(); let frames = micFrames + sysFrames; let l = max(micLevel, sysLevel); levelLock.unlock()
    if !announced && frames > 0 {
        announced = true
        post("com.snoopy.audio.state", "recording")
    }
    if announced { post("com.snoopy.audio.level", String(format: "%.3f", l)) }
}

func stopRecording(_ status: String) {
    guard let s = session else { return }
    session = nil
    levelTimer?.invalidate()
    levelTimer = nil
    if hasMic { stopMic() }
    if hasSys { stopSys() }
    destroyTap()
    let end = Date().timeIntervalSince1970
    let mic = hasMic, sys = hasSys
    levelLock.lock()
    let heard = sysHeard, mh = micHost, sh = sysHost
    levelLock.unlock()
    hasMic = false
    hasSys = false
    post("com.snoopy.audio.state", "stopped")
    guard mic || sys else { return }
    // Seconds the laptop's sound started after the mic, from the clocks
    // both stamped on their first samples.
    var shiftSeconds = 0.0
    if mh > 0 && sh > 0 {
        shiftSeconds = (Double(AudioConvertHostTimeToNanos(sh)) - Double(AudioConvertHostTimeToNanos(mh))) / 1e9
    }
    finishing.enter()
    work.async {
        var echo = false
        if mic {
            let raw = s.dir.appendingPathComponent("\(s.stem)-mic-raw.m4a")
            let out = s.dir.appendingPathComponent("\(s.stem)-mic.m4a")
            let sysURL = sys && heard ? s.dir.appendingPathComponent("\(s.stem)-sys.m4a") : nil
            // WebRTC's processing lives in helpers/audio_finish, a separate
            // program, so it can improve without rebuilding this app (which
            // makes macOS ask for the microphone again). Our own version
            // below is the fallback when it's missing or fails.
            var done = false
            let finisher = Bundle.main.bundleURL.deletingLastPathComponent()
                .appendingPathComponent("audio_finish")
            if FileManager.default.isExecutableFile(atPath: finisher.path) {
                let p = Process()
                p.executableURL = finisher
                p.arguments = [raw.path, sysURL?.path ?? "-", String(Int(shiftSeconds * 48000)), out.path]
                if (try? p.run()) != nil {
                    p.waitUntilExit()
                    done = p.terminationStatus == 0
                    echo = done && sysURL != nil
                }
                if !done { log("audio_finish failed; using the built-in cleanup") }
            }
            if !done {
                let rate = (try? AVAudioFile(forReading: raw))?.processingFormat.sampleRate ?? 48000
                do {
                    echo = try finishMic(raw: raw, sys: sysURL, shift: Int(shiftSeconds * rate), out: out)
                    done = true
                } catch {
                    log("finishing the mic failed: \(error)")
                    try? FileManager.default.removeItem(at: out)
                    try? FileManager.default.moveItem(at: raw, to: out)
                }
            }
            if done { try? FileManager.default.removeItem(at: raw) }
        }
        let meta: [String: Any] = [
            "start": s.start,
            "end": end,
            "mic": mic ? "\(s.stem)-mic.m4a" : NSNull(),
            "sys": sys ? "\(s.stem)-sys.m4a" : NSNull(),
            "echo_removed": echo,
            "status": status,
        ]
        if let data = try? JSONSerialization.data(withJSONObject: meta, options: [.prettyPrinted]) {
            try? data.write(to: s.dir.appendingPathComponent("\(s.stem).json"))
        }
        finishing.leave()
    }
}

/// Echo removal and leveling run here after each recording, off the main
/// thread so a new recording can start meanwhile.
let work = DispatchQueue(label: "snoopy.audio.finish")
let finishing = DispatchGroup()

func quit() {
    stopRecording("abandoned")
    finishing.wait()
    destroyTap()
    exit(0)
}

// ── Run ─────────────────────────────────────────────────────────────────

let args = CommandLine.arguments
if args.count == 4, args[1] == "level" { levelFile(args[2], args[3]); exit(0) }
if args.count == 6, args[1] == "clean" {
    let t = Date()
    let ran = (try? finishMic(raw: URL(fileURLWithPath: args[2]), sys: URL(fileURLWithPath: args[3]),
                              shift: Int(args[4]) ?? 0, out: URL(fileURLWithPath: args[5]))) ?? false
    log(String(format: "clean %@ in %.1fs", ran ? "removed echo" : "leveled only", Date().timeIntervalSince(t)))
    exit(0)
}
// `auth mic` and `auth sys` only ask (the setup checklist's Allow), then quit.
if args.count == 3, args[1] == "auth" {
    if args[2] == "mic" {
        AVCaptureDevice.requestAccess(for: .audio) { _ in exit(0) }
        RunLoop.main.run()
    }
    // macOS asks for system audio the first time a tap's device runs.
    if makeTap(), AudioDeviceCreateIOProcIDWithBlock(&ioProc, aggID, sysQueue, { _, _, _, _, _ in }) == noErr,
       let p = ioProc {
        AudioDeviceStart(aggID, p)
        Thread.sleep(forTimeInterval: 0.5)
        AudioDeviceStop(aggID, p)
        AudioDeviceDestroyIOProcID(aggID, p)
    }
    destroyTap()
    exit(0)
}
guard args.count >= 3, args[1] == "serve" else {
    log("usage: audio_helper serve <audio dir> [<day>/<stem>] | level <in> <out> | auth mic|sys")
    exit(2)
}
let root = URL(fileURLWithPath: args[2], isDirectory: true)


var lastPing = Date()
center.addObserver(forName: NSNotification.Name("com.snoopy.audio.start"), object: nil,
                   queue: .main) { n in
    if let rel = n.object as? String { startRecording(rel) }
}
center.addObserver(forName: NSNotification.Name("com.snoopy.audio.stop"), object: nil,
                   queue: .main) { _ in stopRecording("ok") }
center.addObserver(forName: NSNotification.Name("com.snoopy.audio.ping"), object: nil,
                   queue: .main) { _ in lastPing = Date() }
signal(SIGTERM, SIG_IGN)
let term = DispatchSource.makeSignalSource(signal: SIGTERM, queue: .main)
term.setEventHandler { quit() }
term.resume()

// Quit about a minute after the menu bar stops pinging (every 15 s), so a
// crashed menu bar never leaves the microphone on. Checking every 10 s is
// enough for that; it used to ride the 24 Hz level clock, waking the helper
// 24 times a second while it waited.
let watchdog = Timer.scheduledTimer(withTimeInterval: 10, repeats: true) { _ in
    if Date().timeIntervalSince(lastPing) > 60 { quit() }
}
watchdog.tolerance = 1

DispatchQueue.main.async {
    if args.count >= 4 { startRecording(args[3]) }
}
RunLoop.main.run()

// ── Offline: level an existing file ─────────────────────────────────────

/// `audio_helper level in out` runs the same leveling over a saved file, for
/// recordings made before it existed and for testing.
func levelFile(_ inPath: String, _ outPath: String) {
    guard let inFile = try? AVAudioFile(forReading: URL(fileURLWithPath: inPath)) else {
        log("can't read \(inPath)"); exit(1)
    }
    let fmt = inFile.processingFormat
    guard let mono = AVAudioFormat(commonFormat: .pcmFormatFloat32, sampleRate: fmt.sampleRate,
                                   channels: 1, interleaved: false),
          let out = try? aacFile(URL(fileURLWithPath: outPath), mono),
          let buf = AVAudioPCMBuffer(pcmFormat: fmt, frameCapacity: 4096),
          let one = AVAudioPCMBuffer(pcmFormat: mono, frameCapacity: 4096) else { exit(1) }
    var agc = AGC()
    while (try? inFile.read(into: buf)) != nil, buf.frameLength > 0 {
        one.frameLength = buf.frameLength
        let step = fmt.isInterleaved ? Int(fmt.channelCount) : 1
        for i in 0..<Int(buf.frameLength) { one.floatChannelData![0][i] = buf.floatChannelData![0][i * step] }
        agc.process(one.floatChannelData![0], Int(one.frameLength), sampleRate: fmt.sampleRate)
        try? out.write(from: one)
    }
}


// ── Echo removal ────────────────────────────────────────────────────────
// On laptop speakers the mic also hears the other side of the call. Both
// sides are saved, so after a recording stops the laptop's own sound is
// used to take that echo out of the mic track: an adaptive filter learns how
// the speakers sound at the mic and subtracts it, then whatever echo is left
// is turned down wherever the far side was louder than you.

final class CFFT {
    let m: Int
    private let log2m: vDSP_Length
    private let setup: FFTSetup
    init(_ m: Int) {
        self.m = m
        log2m = vDSP_Length(Int(log2(Double(m))))
        setup = vDSP_create_fftsetup(log2m, FFTRadix(kFFTRadix2))!
    }
    deinit { vDSP_destroy_fftsetup(setup) }
    func run(_ re: inout [Float], _ im: inout [Float], inverse: Bool) {
        re.withUnsafeMutableBufferPointer { r in
            im.withUnsafeMutableBufferPointer { i in
                var sp = DSPSplitComplex(realp: r.baseAddress!, imagp: i.baseAddress!)
                vDSP_fft_zip(setup, &sp, 1, log2m, FFTDirection(inverse ? FFT_INVERSE : FFT_FORWARD))
            }
        }
        if inverse {
            let k = 1 / Float(m)
            for j in 0..<m { re[j] *= k; im[j] *= k }
        }
    }
}

/// Partitioned-block frequency-domain adaptive filter (overlap-save).
struct EchoCanceller {
    static let N = 256
    let M = 512
    let P: Int
    let fft = CFFT(512)
    var xr: [[Float]], xi: [[Float]], wr: [[Float]], wi: [[Float]]
    var lastRef = [Float](repeating: 0, count: 256)
    var next = 0
    var blocks = 0
    var worse = 0

    init(partitions: Int) {
        P = partitions
        let z = [Float](repeating: 0, count: 512)
        xr = Array(repeating: z, count: partitions)
        xi = xr; wr = xr; wi = xr
    }

    /// One block of N samples: the mic `d` and the laptop's sound `x`.
    /// Returns the mic with the echo taken out, and the echo it removed.
    mutating func process(_ d: [Float], _ x: [Float]) -> (e: [Float], y: [Float]) {
        let N = EchoCanceller.N
        var fr = lastRef + x
        var fi = [Float](repeating: 0, count: M)
        lastRef = x
        fft.run(&fr, &fi, inverse: false)
        xr.removeLast(); xi.removeLast()
        xr.insert(fr, at: 0); xi.insert(fi, at: 0)

        var yr = [Float](repeating: 0, count: M), yi = yr
        for p in 0..<P {
            let a = wr[p], b = wi[p], c = xr[p], q = xi[p]
            for k in 0..<M { yr[k] += a[k] * c[k] - b[k] * q[k]; yi[k] += a[k] * q[k] + b[k] * c[k] }
        }
        fft.run(&yr, &yi, inverse: true)
        let y = Array(yr[N..<M])
        var e = [Float](repeating: 0, count: N)
        var pe: Float = 0, py: Float = 0, px: Float = 0, pd: Float = 0
        for i in 0..<N {
            e[i] = d[i] - y[i]
            pe += e[i] * e[i]; py += y[i] * y[i]; px += x[i] * x[i]; pd += d[i] * d[i]
        }
        blocks += 1
        // Learn only while the far side plays, and slowly while you talk
        // over it (then the error is mostly your voice, not echo).
        if px > Float(N) * 1e-7 {
            var er = [Float](repeating: 0, count: M), ei = er
            for i in 0..<N { er[N + i] = e[i] }
            fft.run(&er, &ei, inverse: false)
            let beta = max(min(1, py / (pe + 1e-9)), blocks < 600 ? 0.25 : 0.03)
            let mu: Float = 0.5 * beta
            var norm = [Float](repeating: 1e-6 * Float(M), count: M)
            for p in 0..<P {
                let c = xr[p], q = xi[p]
                for k in 0..<M { norm[k] += c[k] * c[k] + q[k] * q[k] }
            }
            for p in 0..<P {
                let c = xr[p], q = xi[p]
                for k in 0..<M {
                    let g = mu / norm[k]
                    wr[p][k] += g * (c[k] * er[k] + q[k] * ei[k])
                    wi[p][k] += g * (c[k] * ei[k] - q[k] * er[k])
                }
            }
            // Keep one partition a true N-tap filter each block.
            do {
                let idx = next
                var tr = wr[idx], ti = wi[idx]
                fft.run(&tr, &ti, inverse: true)
                for i in N..<M { tr[i] = 0 }
                for i in 0..<M { ti[i] = 0 }
                fft.run(&tr, &ti, inverse: false)
                wr[idx] = tr; wi[idx] = ti
            }
            next = (next + 1) % P
        }
        // A filter that keeps making things worse has gone off: start over.
        // One bad block is normal (a sound starting); a run of them is not.
        worse = pe > 2 * pd && pd > 1e-9 ? worse + 1 : 0
        if worse > 50 {
            for p in 0..<P { for k in 0..<M { wr[p][k] = 0; wi[p][k] = 0 } }
            worse = 0
        }
        if pe > pd { return (d, [Float](repeating: 0, count: N)) }
        return (e, y)
    }
}

/// Turns down what is left of the echo. How much leaks past the filter is
/// learned from how the leftover rises and falls with the removed echo (your
/// voice doesn't follow the far side, so it doesn't count); only that much
/// is taken out, per frequency, so you aren't cut along with it.
/// Adds one block of delay.
struct EchoSuppressor {
    let N = EchoCanceller.N, M = 512
    let fft = CFFT(512)
    let win: [Float] = (0..<512).map { sqrtf(0.5 - 0.5 * cosf(2 * .pi * Float($0) / 512)) }
    var ePrev = [Float](repeating: 0, count: 256), yPrev = [Float](repeating: 0, count: 256)
    var tail = [Float](repeating: 0, count: 256)
    var gain = [Float](repeating: 1, count: 512)
    var leftover = [Float](repeating: 0, count: 512)   // smoothed residual echo power per bin
    var meanE: Float = 0, meanY: Float = 0, cov: Float = 0, varY: Float = 0
    var leak: Float = 0.1
    /// True when what comes out is mostly leftover echo: don't level it up.
    var mostlyEcho = false

    mutating func process(_ e: [Float], _ y: [Float]) -> [Float] {
        var pe: Float = 0, py: Float = 0
        for i in 0..<N { pe += e[i] * e[i]; py += y[i] * y[i] }
        let a: Float = 0.02
        meanE += a * (pe - meanE); meanY += a * (py - meanY)
        cov += a * ((pe - meanE) * (py - meanY) - cov)
        varY += a * ((py - meanY) * (py - meanY) - varY)
        if varY > 1e-14 { leak = min(0.5, max(0.003, cov / varY)) }

        var er = ePrev + e, yr = yPrev + y
        ePrev = e; yPrev = y
        for i in 0..<M { er[i] *= win[i]; yr[i] *= win[i] }
        var ei = [Float](repeating: 0, count: M), yi = ei
        fft.run(&er, &ei, inverse: false)
        fft.run(&yr, &yi, inverse: false)
        var outPow: Float = 0, echoPow: Float = 0
        for k in 0..<M {
            let se = er[k] * er[k] + ei[k] * ei[k], sy = yr[k] * yr[k] + yi[k] * yi[k]
            let r = leak * sy
            leftover[k] = r > leftover[k] ? r : 0.85 * leftover[k] + 0.15 * r
            let g = max(0.05, 1 - 2 * leftover[k] / (se + 1e-12))
            gain[k] = g < gain[k] ? g : 0.6 * gain[k] + 0.4 * g
            er[k] *= gain[k]; ei[k] *= gain[k]
            outPow += se * gain[k] * gain[k]
            echoPow += min(se, leftover[k]) * gain[k] * gain[k]
        }
        mostlyEcho = outPow < 3 * echoPow + 1e-10
        fft.run(&er, &ei, inverse: true)
        var out = [Float](repeating: 0, count: N)
        for i in 0..<N { out[i] = tail[i] + er[i] * win[i] }
        for i in 0..<N { tail[i] = er[N + i] * win[N + i] }
        return out
    }
}

/// Reads a sound file as mono floats, in whatever pieces are asked for.
final class MonoReader {
    let file: AVAudioFile
    let buf: AVAudioPCMBuffer
    var pending: [Float] = []
    var pos = 0
    var done = false
    var sampleRate: Double { file.processingFormat.sampleRate }

    init?(_ url: URL) {
        guard let f = try? AVAudioFile(forReading: url),
              let b = AVAudioPCMBuffer(pcmFormat: f.processingFormat, frameCapacity: 4096) else { return nil }
        file = f; buf = b
    }

    private func fill() {
        do { try file.read(into: buf, frameCount: 4096) } catch { done = true; return }
        let n = Int(buf.frameLength)
        if n == 0 { done = true; return }
        let ch = Int(buf.format.channelCount), inter = buf.format.isInterleaved
        let data = buf.floatChannelData!
        for i in 0..<n {
            var v: Float = 0
            for c in 0..<ch { v += inter ? data[0][i * ch + c] : data[c][i] }
            pending.append(v / Float(ch))
        }
    }

    func read(_ n: Int) -> [Float] {
        while pending.count - pos < n && !done { fill() }
        let end = min(pos + n, pending.count)
        let out = Array(pending[pos..<end])
        pos = end
        if pos > 1 << 16 { pending.removeFirst(pos); pos = 0 }
        return out
    }

    func skip(_ n: Int) {
        var left = n
        while left > 0 {
            let got = read(min(left, 4096)).count
            if got == 0 { return }
            left -= got
        }
    }
}

/// Makes the final mic track from the raw one: echo removed using the
/// laptop's sound (when given), then leveled. `shift` is how many samples
/// the laptop's sound started after the mic. Returns whether echo removal ran.
@discardableResult
func finishMic(raw: URL, sys: URL?, shift: Int, out: URL) throws -> Bool {
    guard let mic = MonoReader(raw),
          let mono = AVAudioFormat(commonFormat: .pcmFormatFloat32, sampleRate: mic.sampleRate,
                                   channels: 1, interleaved: false),
          let block = AVAudioPCMBuffer(pcmFormat: mono, frameCapacity: 4096) else {
        throw NSError(domain: "audio_helper", code: 1)
    }
    let file = try aacFile(out, mono)
    var agc = AGC()
    let skipLevel = ProcessInfo.processInfo.environment["SNOOPY_NO_LEVEL"] != nil   // tests
    var pendingOut: [Float] = []
    func emit(_ samples: [Float], hold: Bool) {
        pendingOut += samples
        while pendingOut.count >= 2048 {
            write(Array(pendingOut[0..<2048]), hold: hold)
            pendingOut.removeFirst(2048)
        }
    }
    func write(_ samples: [Float], hold: Bool) {
        block.frameLength = AVAudioFrameCount(samples.count)
        let dst = block.floatChannelData![0]
        for i in 0..<samples.count { dst[i] = samples[i] }
        if !skipLevel { agc.process(dst, samples.count, sampleRate: mono.sampleRate, hold: hold) }
        try? file.write(from: block)
    }

    var ref: MonoReader? = nil
    if let sys, let r = MonoReader(sys), r.sampleRate == mic.sampleRate { ref = r }
    guard let ref else {
        while true {
            let d = mic.read(4096)
            if d.isEmpty { break }
            write(d, hold: false)
        }
        return false
    }

    // Line the laptop's sound up with the mic, starting it 10 ms early so an
    // echo that reaches the mic a little sooner than the clocks say still
    // falls inside the filter.
    let early = Int(mic.sampleRate * 0.010)
    var lead = shift + early        // zeros to put before the laptop's sound
    if lead < 0 { ref.skip(-lead); lead = 0 }

    let N = EchoCanceller.N
    var aec = EchoCanceller(partitions: 24)   // 24 × 256 samples ≈ 128 ms of echo at 48 kHz
    var res = EchoSuppressor()
    var first = true
    var micEnded = false
    var flush = 0
    while flush < 1 {
        var d = mic.read(N)
        if d.isEmpty { micEnded = true }
        let real = d.count
        if d.count < N { d += [Float](repeating: 0, count: N - d.count) }
        var x: [Float]
        if lead >= N { x = [Float](repeating: 0, count: N); lead -= N }
        else {
            x = [Float](repeating: 0, count: lead) + ref.read(N - lead)
            lead = 0
            if x.count < N { x += [Float](repeating: 0, count: N - x.count) }
        }
        let (e, y) = aec.process(d, x)
        let o = res.process(e, y)
        let hold = res.mostlyEcho
        if first { first = false } else { emit(o, hold: hold) }
        if micEnded { flush += 1 } else if real < N { micEnded = true }
    }
    if !pendingOut.isEmpty { write(pendingOut, hold: false) }
    return true
}
