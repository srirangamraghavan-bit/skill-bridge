import axios from 'axios';
const api=axios.create({baseURL:import.meta.env.VITE_API_URL||'http://localhost:5001/api'});
api.interceptors.request.use(c=>{const t=localStorage.getItem('skillbridge_token');if(t)c.headers.Authorization=`Bearer ${t}`;return c;});
api.interceptors.response.use(r=>r,e=>{if(e.response?.status===401){localStorage.removeItem('skillbridge_token');localStorage.removeItem('skillbridge_user');}return Promise.reject(e);});
export const message=e=>e.response?.data?.error||e.message||'Something went wrong';
export default api;
