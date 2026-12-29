import { create } from "zustand";
import architectureApi from "../services/architectureAPI";
import { getApiErrorMessage } from "../services/api";

export const useArchitectureStore = create((set) => ({
    graphData: null,
    selectedNode: null,
    selectedNodeDetails: null,
    isLoading: false,
    isLoadingDetails: false,
    error: null,
    typeFilter: "all",
    searchQuery: "",

    setTypeFilter: (filter) => set({ typeFilter: filter }),
    setSearchQuery: (query) => set({ searchQuery: query }),

    setSelectedNode: (node) => set({ selectedNode: node }),
    setSelectedNodeDetails: (details) => set({ selectedNodeDetails: details }),

    clearSelection: () => set({ selectedNode: null, selectedNodeDetails: null }),

    fetchGraph: async (repoUrl = null, options = {}) => {
        if (!repoUrl) {
            set({ graphData: null, isLoading: false, error: null });
            return null;
        }

        set({ isLoading: true, error: null });
        try {
            const data = await architectureApi.getGraph(repoUrl, options);
            set({ graphData: data, isLoading: false });
            return data;
        } catch (err) {
            set({
                graphData: null,
                error: getApiErrorMessage(
                    err,
                    "Failed to load architecture graph. Verify the backend is running and the repository is ingested."
                ),
                isLoading: false,
            });
            return null;
        }
    },

    selectNode: async (node, repoUrl = null) => {
        if (!node) {
            set({ selectedNode: null, selectedNodeDetails: null });
            return;
        }

        set({ selectedNode: node, isLoadingDetails: true });

        try {
            const details = await architectureApi.getNodeDetails(node, repoUrl);
            set({
                selectedNodeDetails: details ? { ...node, ...details } : node,
                isLoadingDetails: false,
            });
        } catch {
            set({ selectedNodeDetails: node, isLoadingDetails: false });
        }
    },

    setGraphData: (data) => set({ graphData: data }),
}));

export default useArchitectureStore;
