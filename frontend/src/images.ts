// The images a user attaches (docs/adr/0022): which files are ones, and making them fit what the
// agents take before they are uploaded.

/** The suffixes the studio takes as images; src/optopus_studio/images.py has the same. */
export const IMAGE_SUFFIXES = [".png", ".jpg", ".jpeg", ".gif", ".webp"];
/** The longest edge Claude sees an image at; it shrinks a larger one itself, or refuses it. */
export const MAX_EDGE = 2576;
/** The largest image the server takes. */
export const MAX_IMAGE_BYTES = 3.5 * 1024 * 1024;
/** The most images the server takes with one message. */
export const MAX_MESSAGE_IMAGES = 20;

export function isImage(name: string): boolean {
  return IMAGE_SUFFIXES.some((suffix) => name.toLowerCase().endsWith(suffix));
}

export function imageUrl(project: string, name: string): string {
  return `/api/projects/${project}/uploads/${encodeURIComponent(name)}`;
}

/** The size an image is sent at: its own, or scaled down until its longest edge fits. */
export function fitted(width: number, height: number): { width: number; height: number } {
  const scale = Math.min(1, MAX_EDGE / Math.max(width, height));
  return { width: Math.max(1, Math.round(width * scale)), height: Math.max(1, Math.round(height * scale)) };
}

/**
 * The image as it is uploaded: the file itself when it fits, else a smaller copy. A copy is a PNG,
 * which keeps text sharp, or a JPEG when the image was one or the PNG is too large. A file the
 * browser cannot read is left as it is, for the server to say what is wrong with it.
 */
export async function shrink(file: File): Promise<File> {
  let bitmap: ImageBitmap;
  try {
    bitmap = await createImageBitmap(file);
  } catch {
    return file;
  }
  try {
    const size = fitted(bitmap.width, bitmap.height);
    if (size.width === bitmap.width && file.size <= MAX_IMAGE_BYTES) return file;
    const canvas = document.createElement("canvas");
    canvas.width = size.width;
    canvas.height = size.height;
    const context = canvas.getContext("2d");
    if (!context) return file;
    // A JPEG has no transparency: without this, a transparent background turns black.
    const draw = (background: boolean) => {
      context.clearRect(0, 0, size.width, size.height);
      if (background) {
        context.fillStyle = "#fff";
        context.fillRect(0, 0, size.width, size.height);
      }
      context.drawImage(bitmap, 0, 0, size.width, size.height);
    };
    const encode = (type: string, quality?: number) =>
      new Promise<Blob | null>((resolve) => canvas.toBlob(resolve, type, quality));
    const stem = file.name.replace(/\.[^.]*$/, "");
    if (file.type !== "image/jpeg") {
      draw(false);
      const png = await encode("image/png");
      if (png && png.size <= MAX_IMAGE_BYTES) return new File([png], `${stem}.png`, { type: "image/png" });
    }
    draw(true);
    for (const quality of [0.9, 0.75, 0.5]) {
      const jpeg = await encode("image/jpeg", quality);
      if (jpeg && jpeg.size <= MAX_IMAGE_BYTES) return new File([jpeg], `${stem}.jpg`, { type: "image/jpeg" });
    }
    return file;
  } finally {
    bitmap.close();
  }
}
