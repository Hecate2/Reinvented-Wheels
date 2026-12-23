// 用 macOS Vision 框架识别截图中的文字，输出 "x1,y1,x2,y2<TAB>文字"。
// 由 meituan_ocr.py 自动调用 swiftc 编译并运行。
import Foundation
import Vision
import AppKit

let args = CommandLine.arguments
guard args.count >= 2, let img = NSImage(contentsOfFile: args[1]),
      let tiff = img.tiffRepresentation,
      let rep = NSBitmapImageRep(data: tiff),
      let cg = rep.cgImage else {
    FileHandle.standardError.write("无法读取图片\n".data(using: .utf8)!)
    exit(1)
}
let req = VNRecognizeTextRequest()
req.recognitionLevel = .accurate
req.recognitionLanguages = ["zh-Hans", "en-US"]
req.usesLanguageCorrection = false
try VNImageRequestHandler(cgImage: cg, options: [:]).perform([req])
let w = CGFloat(cg.width), h = CGFloat(cg.height)
for obs in (req.results ?? []) {
    guard let c = obs.topCandidates(1).first else { continue }
    let b = obs.boundingBox
    let x1 = Int(b.minX * w), y1 = Int((1 - b.maxY) * h)
    let x2 = Int(b.maxX * w), y2 = Int((1 - b.minY) * h)
    print("\(x1),\(y1),\(x2),\(y2)\t\(c.string)")
}
