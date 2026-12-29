import axiosInstance from './axiosInstance'

export async function getSprints(params = {}) {
  const { data } = await axiosInstance.get('/sprints', { params })
  return data
}

export async function getSprint(id) {
  const { data } = await axiosInstance.get(`/sprints/${id}`)
  return data
}

export async function createSprint(sprintData) {
  const { data } = await axiosInstance.post('/sprints', sprintData)
  return data
}

export async function updateSprint(id, sprintData) {
  const { data } = await axiosInstance.put(`/sprints/${id}`, sprintData)
  return data
}

export async function activateSprint(id) {
  const { data } = await axiosInstance.post(`/sprints/${id}/activate`)
  return data
}

export async function completeSprint(id) {
  const { data } = await axiosInstance.post(`/sprints/${id}/complete`)
  return data
}

export async function getSprintBoard(id) {
  const { data } = await axiosInstance.get(`/sprints/${id}/board`)
  return data
}

export async function bulkDeleteSprints(deleteData) {
  const { data } = await axiosInstance.post('/sprints/bulk/delete', deleteData)
  return data
}

export async function getSprintBurndown(id) {
  const { data } = await axiosInstance.get(`/sprints/${id}/burndown`)
  return data
}

export async function getVelocity(params = {}) {
  const { data } = await axiosInstance.get('/sprints/velocity/summary', { params })
  return data
}

export async function getOneTicketSprints(params = {}) {
  const { data } = await axiosInstance.get('/sprints/one-ticket', { params })
  return data
}
