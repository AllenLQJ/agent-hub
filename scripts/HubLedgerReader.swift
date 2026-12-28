// macOS one-shot local reader. No network, model, arguments from documents or ledger edits by AI.
// The installer generates a trustedHashes constant for the six bundled Python modules.
import CryptoKit
import Foundation
import Darwin

let fm = FileManager.default
let home = fm.homeDirectoryForCurrentUser
let folder = home.appendingPathComponent(".agent-hub/automation/daily")
let request = folder.appendingPathComponent("reader.request")
let tools = Bundle.main.bundleURL.appendingPathComponent("Contents/Resources/tools")

func check(_ ok: Bool) throws {
    if !ok { throw CocoaError(.fileReadNoPermission) }
}

func privatePath(_ url: URL, _ type: FileAttributeType) throws {
    let a = try fm.attributesOfItem(atPath: url.path)
    try check(a[.type] as? FileAttributeType == type && a[.ownerAccountID] as? UInt32 == getuid()
              && (a[.posixPermissions] as? Int ?? 511) & 0o077 == 0
              && url.resolvingSymlinksInPath().path == url.path)
}

// No enumeration or file contents in permission check, even on success.
let probe = """
import os, pathlib
p=pathlib.Path.home()/'Library/Group Containers/UBF8T346G9.Office/Outlook'
fd=os.open(p,os.O_DIRECTORY|os.O_NOFOLLOW|os.O_RDONLY)
os.close(fd)
print("directory-ok")
"""
let prepare = """
import sys, pathlib
sys.path.insert(0, sys.argv.pop(1))
import personal_fees
personal_fees.ROOT = pathlib.Path.home()/'kb/财务与副业/费用看板'
import fee_service
sys.argv = ['fee_service.py', '--prepare']
fee_service.main()
"""

func run(_ testing: Bool) throws -> Data {
    if !testing {
        let names = try fm.contentsOfDirectory(atPath: tools.path)
        try check(Set(names) == Set(trustedHashes.keys))
        for (name, hash) in trustedHashes {
            for url in [tools.appendingPathComponent(name), home.appendingPathComponent("kb/tools/" + name)] {
                try check(url.resolvingSymlinksInPath().path == url.path)
                let data = try Data(contentsOf: url)
                try check(SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined() == hash)
            }
        }
    }
    let p = Process()
    let pipe = Pipe()
    p.executableURL = URL(fileURLWithPath: "/usr/bin/python3")
    p.arguments = testing ? ["-IBS", "-c", probe] : ["-IBS", "-c", prepare, tools.path]
    p.environment = ["HOME": home.path, "PATH": "/usr/bin:/bin", "LANG": "en_US.UTF-8"]
    p.currentDirectoryURL = URL(fileURLWithPath: "/")
    p.standardInput = FileHandle.nullDevice
    p.standardError = FileHandle.nullDevice
    p.standardOutput = pipe
    try p.run()
    let data = pipe.fileHandleForReading.readDataToEndOfFile()
    p.waitUntilExit()
    try check(p.terminationStatus == 0 && data.count <= 1048576)
    return data
}

umask(0o077)
do {
    try privatePath(folder, .typeDirectory)
    if CommandLine.arguments == [CommandLine.arguments[0], "--probe"] {
        let result = try run(true)
        try check(String(data: result, encoding: .utf8) == "directory-ok\n")
        exit(0)
    }
    try check(CommandLine.arguments.count == 1)
    try privatePath(request, .typeRegular)
    let attrs = try fm.attributesOfItem(atPath: request.path)
    try check(abs((attrs[.modificationDate] as? Date ?? .distantPast).timeIntervalSinceNow) < 30)
    let nonce = try String(contentsOf: request, encoding: .utf8)
    try check(nonce.count == 32 && nonce.allSatisfy { $0.isHexDigit })
    try fm.removeItem(at: request)
    let output = folder.appendingPathComponent("reply-" + nonce)
    do {
        let data = try run(false)
        try data.write(to: output, options: .atomic)
    } catch {
        try Data("failed".utf8).write(to: output, options: .atomic)
        throw error
    }
} catch {
    exit(1)
}
