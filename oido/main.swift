// oido: hears and sees a meeting on this Mac, without joining it.
//
// - Audio: the meeting app's own audio (everyone in the call, even with
//   headphones) plus the microphone (your voice), mixed and written to stdout
//   as raw PCM s16le, 16 kHz, mono — what copiloto.py expects.
// - Image: every few seconds, a capture of the meeting window, saved as JPEG
//   in --frames only when it changed (a shared screen, a new slide).
//
// Uses ScreenCaptureKit: needs "Screen & System Audio Recording" (and
// Microphone) permission for the app that launches it, granted once.
//
//   oido --app com.google.Chrome --hint "Teams|Reunión|Meeting" --frames DIR --every 6

import AVFoundation
import CoreImage
import Foundation
import ImageIO
import ScreenCaptureKit
import UniformTypeIdentifiers

setvbuf(stdout, nil, _IONBF, 0)
func log(_ s: String) { FileHandle.standardError.write(("oido: " + s + "\n").data(using: .utf8)!) }

var args = CommandLine.arguments.dropFirst().makeIterator()
var appId = "com.google.Chrome"
var hint = "Teams|Reunión|Reunion|Meeting|Llamada|Call|Meet"
var framesDir: String? = nil
var every = 6.0
var useMic = true
while let a = args.next() {
  switch a {
  case "--app": appId = args.next() ?? appId
  case "--hint": hint = args.next() ?? hint
  case "--frames": framesDir = args.next()
  case "--every": every = Double(args.next() ?? "6") ?? 6
  case "--sin-mic": useMic = false
  default: log("argumento desconocido \(a)")
  }
}

// ---------------------------------------------------------------- audio mix

final class Mixer {
  private var app = [Int16]()
  private var mic = [Int16]()
  private let lock = NSLock()
  private let chunk = 480 // 30 ms at 16 kHz
  private var micFloor = 300.0
  private var gate = 0.0

  func push(_ s: [Int16], mic isMic: Bool) {
    lock.lock(); if isMic { mic += s } else { app += s }; lock.unlock()
  }

  // Every 30 ms: whatever each source has (silence if a source is behind)
  func drain() {
    lock.lock()
    let n = max(min(max(app.count, mic.count), chunk * 4), 0)
    if n == 0 { lock.unlock(); return }
    // The meeting comes first: the mic only passes when it is clear, close
    // speech (noise gate), and it ducks while someone in the call is talking
    func rms(_ a: [Int16], _ k: Int) -> Double {
      let m = min(k, a.count); if m == 0 { return 0 }
      var acc = 0.0; for i in 0..<m { let x = Double(a[i]); acc += x * x }
      return (acc / Double(m)).squareRoot()
    }
    let appLevel = rms(app, n)
    let micLevel = rms(mic, n)
    micFloor = micLevel < micFloor ? micLevel : 0.995 * micFloor + 0.005 * micLevel
    let gateOpen = micLevel > max(700, micFloor * 3.2)
    gate = gateOpen ? 1 : max(0, gate - 0.08)          // short release, no clipped word ends
    let duck = appLevel > 500 ? 0.25 : 1.0
    let micGain = 0.8 * gate * duck
    var out = [Int16](repeating: 0, count: n)
    for i in 0..<n {
      let v = Double(i < app.count ? app[i] : 0) + micGain * Double(i < mic.count ? mic[i] : 0)
      out[i] = Int16(clamping: Int(v))
    }
    app.removeFirst(min(n, app.count)); mic.removeFirst(min(n, mic.count))
    // Never let one source run far ahead (keeps the two aligned)
    if app.count > 16000 { app.removeFirst(app.count - 16000) }
    if mic.count > 16000 { mic.removeFirst(mic.count - 16000) }
    lock.unlock()
    out.withUnsafeBufferPointer { FileHandle.standardOutput.write(Data(buffer: $0)) }
  }
}

let target = AVAudioFormat(commonFormat: .pcmFormatInt16, sampleRate: 16000, channels: 1, interleaved: true)!

final class Output: NSObject, SCStreamOutput, SCStreamDelegate {
  let mixer: Mixer
  var converters: [String: AVAudioConverter] = [:]
  init(mixer: Mixer) { self.mixer = mixer }

  func stream(_ stream: SCStream, didOutputSampleBuffer sb: CMSampleBuffer, of type: SCStreamOutputType) {
    guard type == .audio || type == .microphone, sb.isValid,
          let fd = sb.formatDescription, let asbd = fd.audioStreamBasicDescription else { return }
    var desc = asbd
    guard let fmt = AVAudioFormat(streamDescription: &desc) else { return }
    let frames = AVAudioFrameCount(sb.numSamples)
    guard let pcm = AVAudioPCMBuffer(pcmFormat: fmt, frameCapacity: frames) else { return }
    pcm.frameLength = frames
    guard CMSampleBufferCopyPCMDataIntoAudioBufferList(sb, at: 0, frameCount: Int32(frames), into: pcm.mutableAudioBufferList) == noErr else { return }
    let key = "\(type == .microphone)-\(fmt.sampleRate)-\(fmt.channelCount)"
    if converters[key] == nil { converters[key] = AVAudioConverter(from: fmt, to: target) }
    guard let conv = converters[key] else { return }
    let cap = AVAudioFrameCount(Double(frames) * 16000 / fmt.sampleRate) + 32
    guard let out = AVAudioPCMBuffer(pcmFormat: target, frameCapacity: cap) else { return }
    var fed = false
    var err: NSError?
    conv.convert(to: out, error: &err) { _, status in
      if fed { status.pointee = .noDataNow; return nil }
      fed = true; status.pointee = .haveData; return pcm
    }
    guard err == nil, let p = out.int16ChannelData else { return }
    mixer.push(Array(UnsafeBufferPointer(start: p[0], count: Int(out.frameLength))), mic: type == .microphone)
  }

  func stream(_ stream: SCStream, didStopWithError error: Error) {
    log("la captura se detuvo: \(error.localizedDescription)"); exit(2)
  }
}

// ---------------------------------------------------------------- frames

func meetingWindow(_ content: SCShareableContent) -> SCWindow? {
  let re = try? NSRegularExpression(pattern: hint, options: [.caseInsensitive])
  let wins = content.windows.filter { $0.owningApplication?.bundleIdentifier == appId && $0.isOnScreen && $0.frame.width > 400 }
  let byTitle = wins.first { w in
    guard let t = w.title, let re else { return false }
    return re.firstMatch(in: t, range: NSRange(t.startIndex..., in: t)) != nil
  }
  return byTitle ?? wins.max { $0.frame.width * $0.frame.height < $1.frame.width * $1.frame.height }
}

// A tiny grayscale thumbnail, to tell whether the window changed
func signature(_ img: CGImage) -> [UInt8] {
  let w = 32, h = 18
  var px = [UInt8](repeating: 0, count: w * h)
  let ctx = CGContext(data: &px, width: w, height: h, bitsPerComponent: 8, bytesPerRow: w, space: CGColorSpaceCreateDeviceGray(), bitmapInfo: 0)!
  ctx.interpolationQuality = .low
  ctx.draw(img, in: CGRect(x: 0, y: 0, width: w, height: h))
  return px
}

func changed(_ a: [UInt8], _ b: [UInt8]) -> Bool {
  guard a.count == b.count else { return true }
  var diff = 0
  for i in 0..<a.count where abs(Int(a[i]) - Int(b[i])) > 18 { diff += 1 }
  return diff > a.count / 12
}

func save(_ img: CGImage, to dir: String) {
  let name = "\(dir)/frame-\(Int(Date().timeIntervalSince1970)).jpg"
  guard let dest = CGImageDestinationCreateWithURL(URL(fileURLWithPath: name) as CFURL, UTType.jpeg.identifier as CFString, 1, nil) else { return }
  CGImageDestinationAddImage(dest, img, [kCGImageDestinationLossyCompressionQuality: 0.72] as CFDictionary)
  if CGImageDestinationFinalize(dest) { log("imagen \(name)") }
}

// ---------------------------------------------------------------- main

let mixer = Mixer()
let output = Output(mixer: mixer)

Task {
  do {
    let content = try await SCShareableContent.excludingDesktopWindows(false, onScreenWindowsOnly: false)
    guard let display = content.displays.first else { log("no hay pantalla"); exit(1) }
    let apps = content.applications.filter { $0.bundleIdentifier == appId }
    if apps.isEmpty { log("\(appId) no está abierto: solo se escuchará el micrófono") }
    let filter = SCContentFilter(display: display, including: apps, exceptingWindows: [])
    let cfg = SCStreamConfiguration()
    cfg.capturesAudio = true
    cfg.excludesCurrentProcessAudio = true
    cfg.sampleRate = 48000
    cfg.channelCount = 1
    cfg.captureMicrophone = useMic
    // Video is not used from this stream: keep it as small as possible
    cfg.width = 2; cfg.height = 2
    cfg.minimumFrameInterval = CMTime(value: 1, timescale: 1)
    let stream = SCStream(filter: filter, configuration: cfg, delegate: output)
    let q = DispatchQueue(label: "oido.audio")
    try stream.addStreamOutput(output, type: .audio, sampleHandlerQueue: q)
    if useMic { try stream.addStreamOutput(output, type: .microphone, sampleHandlerQueue: q) }
    try await stream.startCapture()
    log("escuchando \(apps.isEmpty ? "micrófono" : appId)\(useMic && !apps.isEmpty ? " + micrófono" : "")")

    let timer = DispatchSource.makeTimerSource(queue: DispatchQueue(label: "oido.mix"))
    timer.schedule(deadline: .now(), repeating: .milliseconds(30))
    timer.setEventHandler { mixer.drain() }
    timer.resume()
    _ = timer

    guard let dir = framesDir else { return }
    try? FileManager.default.createDirectory(atPath: dir, withIntermediateDirectories: true)
    var last: [UInt8] = []
    while true {
      try? await Task.sleep(nanoseconds: UInt64(every * 1_000_000_000))
      guard let now = try? await SCShareableContent.excludingDesktopWindows(true, onScreenWindowsOnly: true),
            let win = meetingWindow(now) else { continue }
      let wf = SCContentFilter(desktopIndependentWindow: win)
      let c = SCStreamConfiguration()
      // Real pixels of the window, capped so a 5K display does not make huge files
      let scale = min(CGFloat(wf.pointPixelScale), 2560 / max(wf.contentRect.width, 1))
      c.width = Int(wf.contentRect.width * scale); c.height = Int(wf.contentRect.height * scale)
      c.showsCursor = false
      guard let img = try? await SCScreenshotManager.captureImage(contentFilter: wf, configuration: c) else { continue }
      let sig = signature(img)
      if changed(sig, last) { last = sig; save(img, to: dir) }
    }
  } catch {
    log("no se pudo capturar: \(error.localizedDescription)")
    exit(1)
  }
}

signal(SIGTERM) { _ in exit(0) }
signal(SIGINT) { _ in exit(0) }
RunLoop.main.run()
