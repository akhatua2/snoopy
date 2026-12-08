// location_helper.swift — one location fix (plus its address) via CoreLocation.
//
// macOS only grants location to an app bundle that says why it wants it, so
// this runs as LocationHelper.app, launched with `open` like CalendarHelper:
//
//   open -g -a LocationHelper.app --args /path/to/out.json
//
// It writes one JSON object to the file and quits:
//   {"status": "ok", "latitude": …, "longitude": …, "altitude": …,
//    "accuracy": …, "address": …, "locality": …, "admin_area": …, "country": …}
//   {"status": "denied"}       Location Services is off or Snoopy isn't allowed
//   {"status": "unavailable"}  no fix within the time limit
// Unless denied, it also says which Wi-Fi network the Mac is on ("wifi",
// empty when none), which macOS tells only an app allowed Location.
//
// Build (ad-hoc signed so macOS can remember the permission):
//   swiftc -O location_helper.swift -o LocationHelper.app/Contents/MacOS/location_helper
//   codesign -s - --force LocationHelper.app

import CoreLocation
import CoreWLAN
import Foundation

let outPath = CommandLine.arguments.count > 1 ? CommandLine.arguments[1] : nil

func finish(_ given: [String: Any]) -> Never {
    var result = given
    if (result["status"] as? String) != "denied" {
        let wifi = CWWiFiClient.shared().interface()
        result["wifi"] = (wifi?.powerOn() ?? false) ? (wifi?.ssid() ?? "") : ""
    }
    let data = (try? JSONSerialization.data(withJSONObject: result, options: [.sortedKeys]))
        ?? Data("{}".utf8)
    if let path = outPath {
        // Write then rename, so the reader never sees half a file.
        let tmp = path + ".part"
        FileManager.default.createFile(atPath: tmp, contents: data)
        _ = try? FileManager.default.removeItem(atPath: path)
        try? FileManager.default.moveItem(atPath: tmp, toPath: path)
    } else {
        FileHandle.standardOutput.write(data)
    }
    exit(0)
}

final class Fix: NSObject, CLLocationManagerDelegate {
    let manager = CLLocationManager()

    func start() {
        manager.delegate = self
        manager.desiredAccuracy = kCLLocationAccuracyHundredMeters
        check(manager.authorizationStatus)
    }

    func check(_ status: CLAuthorizationStatus) {
        switch status {
        case .notDetermined:
            manager.requestWhenInUseAuthorization()  // shows the system prompt
        case .denied, .restricted:
            finish(["status": "denied"])
        default:
            manager.requestLocation()
        }
    }

    func locationManagerDidChangeAuthorization(_ manager: CLLocationManager) {
        check(manager.authorizationStatus)
    }

    func locationManager(_ manager: CLLocationManager, didUpdateLocations locations: [CLLocation]) {
        guard let loc = locations.last else { return }
        var result: [String: Any] = [
            "status": "ok",
            "latitude": loc.coordinate.latitude,
            "longitude": loc.coordinate.longitude,
            "altitude": loc.altitude,
            "accuracy": loc.horizontalAccuracy,
        ]
        CLGeocoder().reverseGeocodeLocation(loc) { marks, _ in
            if let p = marks?.first {
                let street = [p.subThoroughfare, p.thoroughfare].compactMap { $0 }
                    .joined(separator: " ")
                let parts = [street, p.locality, p.administrativeArea, p.postalCode, p.country]
                    .compactMap { $0 }.filter { !$0.isEmpty }
                result["address"] = parts.joined(separator: ", ")
                result["locality"] = p.locality ?? ""
                result["admin_area"] = p.administrativeArea ?? ""
                result["country"] = p.country ?? ""
            }
            finish(result)
        }
    }

    func locationManager(_ manager: CLLocationManager, didFailWithError error: Error) {
        if (error as? CLError)?.code == .denied {
            finish(["status": "denied"])
        }
        // Otherwise CoreLocation keeps trying until the time limit below.
    }
}

let fix = Fix()
fix.start()
// A minute covers the permission prompt on first run; after that a fix
// takes a few seconds.
DispatchQueue.main.asyncAfter(deadline: .now() + 60) { finish(["status": "unavailable"]) }
RunLoop.main.run()
