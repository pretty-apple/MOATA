import { open, realpath, stat } from "node:fs/promises";
import { basename, extname, sep } from "node:path";
import type { Json, NotionClient } from "./client.ts";

const SINGLE_PART_LIMIT = 20 * 1024 * 1024;
const PART_SIZE = 10 * 1024 * 1024;
const CONTENT_TYPES: Record<string, string> = {
  ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif", ".webp": "image/webp", ".svg": "image/svg+xml", ".heic": "image/heic",
  ".pdf": "application/pdf", ".mp4": "video/mp4", ".mov": "video/quicktime", ".webm": "video/webm", ".mp3": "audio/mpeg", ".m4a": "audio/mp4", ".wav": "audio/wav",
  ".txt": "text/plain", ".md": "text/markdown", ".csv": "text/csv", ".json": "application/json", ".zip": "application/zip",
  ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
  ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
  ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
};

/** 비밀 정보가 들어 있을 만한 파일은 노션에 올리지 않는다. */
export function isSensitivePath(path: string): boolean {
  return path.split(sep).some((part) => part.startsWith(".") && part.length > 1) || /\.(pem|key|p12|pfx|keystore|jks|tfvars|tfstate)$|(^|[/\\])(id_rsa|id_ed25519|credentials|secrets?)(\.[^/\\]*)?$/i.test(path);
}

export async function uploadFile(client: NotionClient, inputPath: string): Promise<{ id: string; name: string; contentType: string }> {
  const path = await realpath(inputPath); // 심볼릭 링크가 가리키는 실제 파일로 검사한다
  if (isSensitivePath(path)) throw new Error("숨김 폴더나 키·환경 변수 파일은 올릴 수 없습니다. 공유해도 되는 파일이면 다른 위치로 복사해서 올리세요.");
  const info = await stat(path);
  if (!info.isFile() || info.size === 0) throw new Error("비어 있거나 파일이 아닙니다.");
  const name = basename(path);
  const contentType = CONTENT_TYPES[extname(name).toLowerCase()];
  if (!contentType) throw new Error(`지원하지 않는 확장자입니다: ${extname(name) || "없음"}. 지원: ${Object.keys(CONTENT_TYPES).join(" ")}`);

  const partCount = info.size > SINGLE_PART_LIMIT ? Math.ceil(info.size / PART_SIZE) : 1;
  const isMultiPart = partCount > 1;
  const upload = await client.post("/v1/file_uploads", {
    mode: isMultiPart ? "multi_part" : "single_part", filename: name, content_type: contentType, ...(isMultiPart ? { number_of_parts: partCount } : {}),
  });
  const file = await open(path);
  try {
    for (let part = 0; part < partCount; part++) {
      const size = isMultiPart ? Math.min(PART_SIZE, info.size - part * PART_SIZE) : info.size;
      const buffer = new Uint8Array(size);
      for (let done = 0; done < size; ) {
        const { bytesRead } = await file.read(buffer, done, size - done, part * PART_SIZE + done);
        if (!bytesRead) throw new Error("올리는 도중 파일이 바뀌었습니다. 다시 시도하세요.");
        done += bytesRead;
      }
      const form = new FormData();
      form.append("file", new Blob([buffer], { type: contentType }), name);
      if (isMultiPart) form.append("part_number", String(part + 1));
      await client.upload(`/v1/file_uploads/${upload.id}/send`, form);
    }
  } finally {
    await file.close();
  }
  if (isMultiPart) await client.post(`/v1/file_uploads/${upload.id}/complete`);
  return { id: upload.id, name, contentType };
}

export function fileBlock(source: { id?: string; url?: string; contentType: string }, caption = ""): Json {
  const group = source.contentType.split("/")[0];
  const type = ["image", "video", "audio"].includes(group) ? group : source.contentType === "application/pdf" ? "pdf" : "file";
  const target = source.id ? { type: "file_upload", file_upload: { id: source.id } } : { type: "external", external: { url: source.url } };
  return { type, [type]: { ...target, ...(caption ? { caption: [{ type: "text", text: { content: caption } }] } : {}) } };
}

export const contentTypeOf = (url: string) => CONTENT_TYPES[extname(new URL(url).pathname).toLowerCase()] ?? "application/octet-stream";
