import axiosInstance from './axiosInstance'

export async function getAgents(params = {}) {
  const { data } = await axiosInstance.get('/agents', { params })
  return data
}

export async function getAgent(id) {
  const { data } = await axiosInstance.get(`/agents/${id}`)
  return data
}

export async function registerAgent(agentData) {
  const { data } = await axiosInstance.post('/agents/register', agentData)
  return data
}

export async function updateAgent(id, agentData) {
  const { data } = await axiosInstance.put(`/agents/${id}`, agentData)
  return data
}

export async function heartbeat(id) {
  const { data } = await axiosInstance.post(`/agents/${id}/heartbeat`)
  return data
}

export async function rotateKey(id) {
  const { data } = await axiosInstance.post(`/agents/${id}/rotate-key`)
  return data
}

export async function bulkDeleteAgents(deleteData) {
  const { data } = await axiosInstance.post('/agents/bulk/delete', deleteData)
  return data
}

export async function getAgentPerformance(id) {
  const { data } = await axiosInstance.get(`/agents/${id}/performance`)
  return data
}

export async function getAgentLeaderboard() {
  const { data } = await axiosInstance.get('/agents/leaderboard')
  return data
}

export async function getAgentSparkline(agentId) {
  const { data } = await axiosInstance.get(`/agents/${agentId}/sparkline`)
  return data
}
