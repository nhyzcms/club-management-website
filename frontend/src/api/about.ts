import { createRequest } from "./shared";
import { cachedRequest, invalidateCachedRequest } from "./appShellData";

const request = createRequest("/about");
const overviewKey = "public:about-overview";

export interface AboutBlock {
  key: string;
  title: string;
  content: string;
  order: number;
  panorama_url: string;
  document_url: string | null;
  document_name: string;
  updated_at: string;
}

export interface ClubOverview {
  founded: string;
  advisor: string;
  intro: string;
  updated_at: string;
}

export interface AboutPageData {
  blocks: AboutBlock[];
  overview: ClubOverview;
  updated_at: string;
}

export const aboutApi = {
  get: () => request("/") as Promise<AboutPageData>,
  updateBlock: (key: string, data: FormData | Record<string, string>) => {
    const isForm = data instanceof FormData;
    return request(`/blocks/${key}/`, {
      method: "PATCH",
      body: isForm ? data : JSON.stringify(data),
    }) as Promise<AboutBlock>;
  },
  getOverview: () => cachedRequest(overviewKey, () => request<ClubOverview>("/overview/"), { ttlMs: 15_000 }),
  updateOverview: async (data: { founded: string; advisor: string; intro: string }) => {
    const updated = await request<ClubOverview>("/overview/", { method: "PUT", body: JSON.stringify(data) });
    invalidateCachedRequest(overviewKey);
    return updated;
  },
};
