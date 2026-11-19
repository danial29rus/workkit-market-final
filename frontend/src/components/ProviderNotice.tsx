import { AlertTriangle } from 'lucide-react'
import { useSite } from '../site'

export default function ProviderNotice(){
  const site=useSite()
  return <div className="providerNotice" role="alert"><AlertTriangle size={16}/><span>Наблюдаются задержки у партнёра, выдающего коды. Если код не пришёл в течение 15 минут после оплаты — напишите нам на <a href={`mailto:${site.support_email}`}>{site.support_email}</a>.</span></div>
}
