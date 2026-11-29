import CoreText
import Foundation

let names = ["PingFangSC-Regular", "PingFangTC-Regular"]
let descriptors = names.map {
    CTFontDescriptorCreateWithAttributes([kCTFontNameAttribute: $0] as CFDictionary)
}
let finished = DispatchSemaphore(value: 0)
CTFontDescriptorMatchFontDescriptorsWithProgressHandler(descriptors as CFArray, nil) { state, progress in
    print("Font download state: \(state.rawValue), \(progress)")
    if state == .didFinish { finished.signal() }
    return true
}
guard finished.wait(timeout: .now() + 240) == .success else {
    fatalError("Timed out downloading public PingFang fonts")
}
for descriptor in descriptors {
    let font = CTFontCreateWithFontDescriptor(descriptor, 16, nil)
    print("Font URL: \(String(describing: CTFontCopyAttribute(font, kCTFontURLAttribute)))")
}
