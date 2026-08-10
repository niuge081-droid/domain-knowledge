import Foundation
import ImageIO
import Vision

struct BoundingBox: Codable {
    let x: Double
    let y: Double
    let width: Double
    let height: Double
}

struct ObservationOutput: Codable {
    let text: String
    let confidence: Double
    let bounding_box: BoundingBox
}

struct FrameOutput: Codable {
    let image: String
    let observations: [ObservationOutput]
}

struct OCRPayload: Codable {
    let frames: [FrameOutput]
}

enum OCRError: Error {
    case imageUnreadable(String)
    case visionFailed(String)
}

func recognize(path: String) throws -> FrameOutput {
    let url = URL(fileURLWithPath: path)
    guard
        let source = CGImageSourceCreateWithURL(url as CFURL, nil),
        let image = CGImageSourceCreateImageAtIndex(source, 0, nil)
    else {
        throw OCRError.imageUnreadable(url.lastPathComponent)
    }

    let request = VNRecognizeTextRequest()
    request.recognitionLevel = .accurate
    request.recognitionLanguages = ["zh-Hans", "en-US"]
    request.usesLanguageCorrection = true

    do {
        try VNImageRequestHandler(cgImage: image, options: [:]).perform([request])
    } catch {
        throw OCRError.visionFailed(url.lastPathComponent)
    }

    let observations: [ObservationOutput] = (request.results ?? []).compactMap { observation in
        guard let candidate = observation.topCandidates(1).first else {
            return nil
        }
        let box = observation.boundingBox
        return ObservationOutput(
            text: candidate.string,
            confidence: Double(candidate.confidence),
            bounding_box: BoundingBox(
                x: box.origin.x,
                y: box.origin.y,
                width: box.size.width,
                height: box.size.height
            )
        )
    }
    return FrameOutput(
        image: url.lastPathComponent,
        observations: observations
    )
}

do {
    let paths = Array(CommandLine.arguments.dropFirst())
    if paths.isEmpty {
        FileHandle.standardError.write(
            Data("usage: vision-ocr <image> [image...]\n".utf8)
        )
        exit(2)
    }
    let frames = try paths.map { try recognize(path: $0) }
    let encoder = JSONEncoder()
    encoder.outputFormatting = [.sortedKeys]
    let data = try encoder.encode(OCRPayload(frames: frames))
    FileHandle.standardOutput.write(data)
    FileHandle.standardOutput.write(Data("\n".utf8))
} catch OCRError.imageUnreadable(let name) {
    FileHandle.standardError.write(Data("image unreadable: \(name)\n".utf8))
    exit(3)
} catch OCRError.visionFailed(let name) {
    FileHandle.standardError.write(Data("vision failed: \(name)\n".utf8))
    exit(4)
} catch {
    FileHandle.standardError.write(Data("unexpected OCR failure\n".utf8))
    exit(5)
}
