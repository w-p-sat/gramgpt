import {
  AreaChart, Area, XAxis, YAxis,
  CartesianGrid, Tooltip, ResponsiveContainer
} from 'recharts'

export default function DashboardChart({ data }) {
  return (
    <ResponsiveContainer width="100%" height="100%">
      <AreaChart data={data}>
        <defs>
          <linearGradient id="messagesFill" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor="#a3ff12" stopOpacity={0.2}/>
            <stop offset="100%" stopColor="#a3ff12" stopOpacity={0}/>
          </linearGradient>
        </defs>
        <CartesianGrid stroke="#ffffff0b" vertical={false}/>
        <XAxis dataKey="day" tickFormatter={day => day.slice(5).split('-').reverse().join('.')}
          stroke="#666" tickLine={false} axisLine={false} fontSize={11}/>
        <YAxis stroke="#666" allowDecimals={false} tickLine={false} axisLine={false} fontSize={11}/>
        <Tooltip contentStyle={{ background: '#171c18', border: '1px solid #ffffff18', borderRadius: 12, color: '#fff' }}/>
        <Area type="monotone" dataKey="messages" name="Публікації" stroke="#a3ff12" strokeWidth={2} fill="url(#messagesFill)"/>
        <Area type="monotone" dataKey="leads" name="Звернення" stroke="#547a37" strokeWidth={2} fill="transparent"/>
      </AreaChart>
    </ResponsiveContainer>
  )
}
