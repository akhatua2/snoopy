// camera_helper.swift — one small photo from the Mac's built-in camera.
//
// macOS only grants the camera to an app bundle that says why it wants it,
// so this runs as CameraHelper.app, launched with `open` like LocationHelper:
//
//   open -g -a CameraHelper.app --args /path/to/photo.jpg /path/to/out.json
//
// It waits for the camera's exposure to settle (the picture stops getting
// brighter; at most 4 s), saves one frame as a JPEG 640 px wide and writes
// one JSON object, then quits:
//   {"status": "ok", "path": …, "width": …, "height": …, "brightness": 0..1}
//   {"status": "denied"}   the camera isn't allowed
//   {"status": "busy"}     another app (a call) is using the camera; left alone
//   {"status": "none"}     no camera (lid closed on an external display)
//   {"status": "failed"}   no frame within the time limit
//
//   open -g -a CameraHelper.app --args auth
// only asks for the camera (the setup checklist's Allow), and quits.
//
// Build, signed with the same Apple Development identity as Snoopy.app so
// macOS keeps the permission across rebuilds:
//   swiftc -O camera_helper.swift -o CameraHelper.app/Contents/MacOS/camera_helper
//   codesign --force -s "$(security find-identity -v -p codesigning | \
//       awk '/Apple Development/ {print $2; exit}')" CameraHelper.app

import AVFoundation
import CoreImage
import Foundation

let args = CommandLine.arguments
if args.count == 2, args[1] == "auth" {
    AVCaptureDevice.requestAccess(for: .video) { _ in exit(0) }
    RunLoop.main.run()
}
guard args.count >= 3 else {
    FileHandle.standardError.write("usage: camera_helper <photo.jpg> <out.json>\n".data(using: .utf8)!)
    exit(2)
}
let photoPath = args[1], outPath = args[2]

func finish(_ result: [String: Any]) -> Never {
    let data = (try? JSONSerialization.data(withJSONObject: result, options: [.sortedKeys]))
        ?? Data("{}".utf8)
    // Write then rename, so the reader never sees half a file.
    let tmp = outPath + ".part"
    FileManager.default.createFile(atPath: tmp, contents: data)
    _ = try? FileManager.default.removeItem(atPath: outPath)
    try? FileManager.default.moveItem(atPath: tmp, toPath: outPath)
    exit(0)
}

final class Grabber: NSObject, AVCaptureVideoDataOutputSampleBufferDelegate {
    let session = AVCaptureSession()
    let queue = DispatchQueue(label: "snoopy.camera")
    var started = 0.0
    var done = false

    func run(_ device: AVCaptureDevice) {
        guard let input = try? AVCaptureDeviceInput(device: device), session.canAddInput(input) else {
            finish(["status": "failed"])
        }
        session.beginConfiguration()
        session.addInput(input)
        let output = AVCaptureVideoDataOutput()
        output.alwaysDiscardsLateVideoFrames = true
        output.videoSettings = [kCVPixelBufferPixelFormatTypeKey as String: kCVPixelFormatType_32BGRA]
        output.setSampleBufferDelegate(self, queue: queue)
        guard session.canAddOutput(output) else { finish(["status": "failed"]) }
        session.addOutput(output)
        session.commitConfiguration()
        started = Date().timeIntervalSince1970
        session.startRunning()
    }

    var lastBrightness: Float = -1
    var steady = 0
    let ctx = CIContext()

    /// Mean brightness 0..1 of a frame, from a 1×1 average.
    func brightness(_ image: CIImage) -> Float {
        guard let f = CIFilter(name: "CIAreaAverage",
                               parameters: [kCIInputImageKey: image,
                                            kCIInputExtentKey: CIVector(cgRect: image.extent)]),
              let out = f.outputImage else { return 0 }
        var px = [UInt8](repeating: 0, count: 4)
        ctx.render(out, toBitmap: &px, rowBytes: 4, bounds: CGRect(x: 0, y: 0, width: 1, height: 1),
                   format: .RGBA8, colorSpace: nil)
        return (Float(px[0]) + Float(px[1]) + Float(px[2])) / (3 * 255)
    }

    func captureOutput(_ output: AVCaptureOutput, didOutput sample: CMSampleBuffer,
                       from connection: AVCaptureConnection) {
        guard !done, let pixels = CMSampleBufferGetImageBuffer(sample) else { return }
        let t = Date().timeIntervalSince1970 - started
        let full = CIImage(cvPixelBuffer: pixels)
        // The camera starts dark and brightens as exposure settles: wait until
        // the picture stops changing (or 4 s, for a really dark room).
        let b = brightness(full)
        steady = abs(b - lastBrightness) < 0.01 ? steady + 1 : 0
        lastBrightness = b
        guard (t > 0.8 && steady >= 5) || t > 4 else { return }
        done = true
        let scale = 640 / full.extent.width
        let image = full.transformed(by: CGAffineTransform(scaleX: scale, y: scale))
        let space = CGColorSpace(name: CGColorSpace.sRGB)!
        let opts = [CIImageRepresentationOption(rawValue: kCGImageDestinationLossyCompressionQuality as String): 0.7]
        guard let jpeg = ctx.jpegRepresentation(of: image, colorSpace: space, options: opts) else {
            finish(["status": "failed"])
        }
        do { try jpeg.write(to: URL(fileURLWithPath: photoPath)) } catch { finish(["status": "failed"]) }
        session.stopRunning()
        finish(["status": "ok", "path": photoPath, "brightness": Double(b), "settle_s": t,
                "width": Int(image.extent.width.rounded()), "height": Int(image.extent.height.rounded())])
    }
}

let grabber = Grabber()

func begin() {
    let found = AVCaptureDevice.DiscoverySession(deviceTypes: [.builtInWideAngleCamera],
                                                 mediaType: .video, position: .unspecified).devices
    guard let camera = found.first ?? AVCaptureDevice.default(for: .video) else { finish(["status": "none"]) }
    if camera.isInUseByAnotherApplication { finish(["status": "busy"]) }
    grabber.run(camera)
}

switch AVCaptureDevice.authorizationStatus(for: .video) {
case .authorized: begin()
case .notDetermined:
    AVCaptureDevice.requestAccess(for: .video) { ok in
        DispatchQueue.main.async { if ok { begin() } else { finish(["status": "denied"]) } }
    }
default: finish(["status": "denied"])
}

// Long enough for the first-run permission prompt.
DispatchQueue.main.asyncAfter(deadline: .now() + 60) { finish(["status": "failed"]) }
RunLoop.main.run()
