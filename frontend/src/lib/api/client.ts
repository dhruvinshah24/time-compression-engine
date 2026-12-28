export const API_BASE = (process.env.NEXT_PUBLIC_API_URL ?? 'http://127.0.0.1:8000/api/v1').replace(/\/$/, '');

async function request(path: string, init?: RequestInit): Promise<unknown> {
  const response = await fetch(`${API_BASE}${path}`, { cache: 'no-store', ...init });
  if (!response.ok) {
    throw new Error(`API request failed (${response.status}): ${path}`);
  }
  return response.json();
}

export const api = {
  jobs: { list: () => request('/jobs/') },
  videos: {
    list: () => request('/videos/'),
    delete: (videoId: string) =>
      request(`/videos/${encodeURIComponent(videoId)}`, { method: 'DELETE' }),
  },
  events: {
    list: (params: Record<string, string> = {}) => {
      const query = new URLSearchParams(params).toString();
      return request(`/events/${query ? `?${query}` : ''}`);
    },
  },
  analytics: () => request('/analytics/'),
  settings: { list: () => request('/settings/') },
  timeline: (videoId: string) => request(`/timeline/${encodeURIComponent(videoId)}`),
  summary: (videoId: string) => request(`/summary/${encodeURIComponent(videoId)}`),
};
