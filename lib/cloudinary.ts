import { unstable_cache } from "next/cache";
import { v2 as cloudinary } from "cloudinary";
import type { GalleryImage } from "./cloudinaryLoader";

cloudinary.config({
  cloud_name: process.env.CLOUDINARY_CLOUD_NAME,
  api_key: process.env.CLOUDINARY_API_KEY,
  api_secret: process.env.CLOUDINARY_API_SECRET,
  secure: true,
});

type SearchResource = {
  public_id: string;
  width: number;
  height: number;
};

function folderExpression(folder: string): string {
  return `folder="${folder}" OR asset_folder="${folder}"`;
}

export async function getGalleryImages(folder: string): Promise<GalleryImage[]> {
  try {
    const res = await cloudinary.search
      .expression(folderExpression(folder))
      .sort_by("created_at", "desc")
      .max_results(500)
      .execute();
    const resources = (res.resources ?? []) as SearchResource[];
    return resources.map((r) => ({
      id: r.public_id,
      src: cloudinary.url(r.public_id, { secure: true }),
      full: cloudinary.url(r.public_id, {
        secure: true,
        transformation: [
          { width: 2400, crop: "limit", quality: "auto:best", fetch_format: "auto" },
        ],
      }),
      width: r.width,
      height: r.height,
    }));
  } catch (err) {
    console.error(`Cloudinary search failed for folder "${folder}":`, err);
    return [];
  }
}

export type Hero = { wide: string; tall: string };

// Where the crop lands is chosen by Cloudinary (gravity: auto), so heads stay
// in the frame. Shapes match the screens they are shown on.
const HERO_SHAPES = {
  wide: { width: 2400, height: 1350 },
  tall: { width: 1200, height: 2130 },
} as const;

function heroUrl(publicId: string, shape: keyof typeof HERO_SHAPES): string {
  return cloudinary.url(publicId, {
    secure: true,
    transformation: [
      {
        ...HERO_SHAPES[shape],
        crop: "fill",
        gravity: "auto",
        quality: "auto:good",
        fetch_format: "auto",
      },
    ],
  });
}

function pickRandom<T>(items: T[]): T {
  return items[Math.floor(Math.random() * items.length)];
}

// Remember the list of photos for 5 minutes instead of asking Cloudinary on
// every visit. The random pick still happens on every visit. Errors are thrown
// so a failed lookup is never remembered.
const getHeroPool = unstable_cache(
  async (): Promise<SearchResource[]> => {
    const slim = (list: unknown): SearchResource[] =>
      ((list ?? []) as SearchResource[]).map(({ public_id, width, height }) => ({
        public_id,
        width,
        height,
      }));
    const tagged = await cloudinary.search
      .expression("resource_type:image AND tags=hero")
      .max_results(100)
      .execute();
    if (tagged.resources?.length) return slim(tagged.resources);
    const all = await cloudinary.search
      .expression(
        ["portraits", "sport", "cars", "wildlife"].map(folderExpression).join(" OR ")
      )
      .max_results(200)
      .execute();
    return slim(all.resources);
  },
  ["hero-pool"],
  { revalidate: 300 }
);

/**
 * A random hero for this visit: a wide photo for wide screens and a tall photo
 * for phones. Falls back to any photo if there is none in the right shape.
 */
export async function getHero(): Promise<Hero | null> {
  try {
    const pool = await getHeroPool();
    if (pool.length === 0) return null;
    const wide = pool.filter((r) => r.width > r.height);
    const tall = pool.filter((r) => r.height > r.width);
    return {
      wide: heroUrl(pickRandom(wide.length ? wide : pool).public_id, "wide"),
      tall: heroUrl(pickRandom(tall.length ? tall : pool).public_id, "tall"),
    };
  } catch (err) {
    console.error("Cloudinary hero lookup failed:", err);
    return null;
  }
}

export async function getCover(folder: string): Promise<string | null> {
  try {
    const tagged = await cloudinary.search
      .expression(`(${folderExpression(folder)}) AND tags=cover`)
      .max_results(1)
      .execute();
    let r = tagged.resources?.[0] as SearchResource | undefined;
    if (!r) {
      const newest = await cloudinary.search
        .expression(folderExpression(folder))
        .sort_by("created_at", "desc")
        .max_results(1)
        .execute();
      r = newest.resources?.[0] as SearchResource | undefined;
    }
    if (!r) return null;
    return cloudinary.url(r.public_id, {
      secure: true,
      transformation: [
        {
          width: 1200,
          height: 900,
          crop: "fill",
          gravity: "auto",
          quality: "auto:best",
          fetch_format: "auto",
        },
      ],
    });
  } catch (err) {
    console.error(`Cloudinary cover lookup failed for folder "${folder}":`, err);
    return null;
  }
}
