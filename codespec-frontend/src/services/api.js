import axios from "axios";

const API_ORIGIN = (import.meta.env.VITE_API_URL || "http://localhost:8000").replace(/\/+$/, "");

export const API_V1_BASE_URL = `${API_ORIGIN}/api/v1`;

export const api = axios.create({
    baseURL: API_V1_BASE_URL,
    headers: {
        "Content-Type": "application/json",
    },
});

export const rootApi = axios.create({
    baseURL: API_ORIGIN,
    headers: {
        "Content-Type": "application/json",
    },
});

export function encodeRepoUrl(repoUrl) {
    if (!repoUrl || !String(repoUrl).trim()) {
        throw new Error("A repository URL is required.");
    }
    return encodeURIComponent(String(repoUrl).trim());
}

export function encodePathSegment(value, label = "value") {
    if (!value || !String(value).trim()) {
        throw new Error(`A ${label} is required.`);
    }
    return encodeURIComponent(String(value).trim());
}

export function getApiErrorMessage(error, fallback = "Request failed.") {
    const data = error?.response?.data;
    if (typeof data?.detail === "string" && data.detail.trim()) {
        return data.detail;
    }
    if (Array.isArray(data?.detail) && data.detail.length > 0) {
        return data.detail
            .map((item) => item?.msg || JSON.stringify(item))
            .join("; ");
    }
    if (typeof data?.message === "string" && data.message.trim()) {
        return data.message;
    }
    if (typeof data?.module === "string" && data.module.trim()) {
        return `${data.module} is not implemented.`;
    }
    return error?.message || fallback;
}

export async function checkHealth() {
    const response = await rootApi.get("/health");
    return response.data;
}

export default api;
