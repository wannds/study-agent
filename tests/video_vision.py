"""Current and tool-requested video frames reach the vision-routed chat model."""
import base64,json,sqlite3,threading,uuid
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
from PIL import Image,ImageDraw
from handwriting_smoke import Case,ROOT

class VisionModel(BaseHTTPRequestHandler):
    calls=[];errors=[];lesson_b='';expected_b=b''
    def log_message(self,*args):pass
    def reply(self,payload):
        raw=json.dumps(payload).encode();self.send_response(200);self.send_header('Content-Type','application/json');self.send_header('Content-Length',str(len(raw)));self.end_headers();self.wfile.write(raw)
    def do_POST(self):
        try:
            body=json.loads(self.rfile.read(int(self.headers['Content-Length'])));VisionModel.calls.append(body)
            assert body['model']=='vision-fixture'
            messages=body['messages'];has_image='image_url' in json.dumps(messages)
            if len(VisionModel.calls)==1:
                user=next(m for m in messages if m['role']=='user' and isinstance(m['content'],list))
                assert '画面一。' in user['content'][0]['text']
                part=next(p for p in user['content'] if p.get('type')=='image_url')
                assert base64.b64decode(part['image_url']['url'].split(',',1)[1])[:2]==b'\xff\xd8'
                result={'choices':[{'finish_reason':'tool_calls','message':{'role':'assistant','content':None,'tool_calls':[{'id':'read-frame-b','type':'function','function':{'name':'read_lesson_images','arguments':json.dumps({'lesson_id':VisionModel.lesson_b})}}]}}]}
            else:
                assert has_image and any(m['role']=='tool' and 'image_count' in m['content'] for m in messages)
                followup=next(m for m in reversed(messages) if m['role']=='user' and isinstance(m['content'],list))
                image=next(p for p in followup['content'] if p.get('type')=='image_url')
                data=base64.b64decode(image['image_url']['url'].split(',',1)[1])
                assert data==VisionModel.expected_b
                assert image['image_url']['url'].startswith('data:image/jpeg;base64,')
                result={'choices':[{'finish_reason':'stop','message':{'role':'assistant','content':'我比较了两个节点的截图。（本地视觉夹具）'}}]}
            self.reply(result)
        except Exception as e:
            VisionModel.errors.append(repr(e));self.send_error(500,str(e))

server=ThreadingHTTPServer(('127.0.0.1',0),VisionModel);threading.Thread(target=server.serve_forever,daemon=True).start();c=Case(ROOT/'target/release/study-agent.exe')
try:
    a,b=uuid.uuid4().hex,uuid.uuid4().hex
    content=f'# 课程\n## 节点甲 00:01\n![截图 00:01](/api/video/assets/{a}/frames/a.jpg)\n画面一。\n## 节点乙 00:02\n![截图 00:02](/api/video/assets/{b}/frames/b.jpg)\n画面二。'
    course=c.api('/courses','POST',{'title':'视频视觉上下文测试','format':'markdown','content':content})
    lessons=c.api('/courses/'+course['id'])['lessons'];assert len(lessons)==2;VisionModel.lesson_b=lessons[1]['id']
    for task_id,filename,color in [(a,'a.jpg','#2355aa'),(b,'b.jpg','#22aa55')]:
        out=c.case/'data'/'video'/task_id/'notes';(out/'frames').mkdir(parents=True)
        image=Image.new('RGB',(320,180),'white');d=ImageDraw.Draw(image);d.rectangle((30,30,290,150),fill=color);image.save(out/'frames'/filename,format='JPEG')
        with sqlite3.connect(c.case/'data'/'study.db') as db:
            db.execute("INSERT INTO video_tasks(id,title,source,options,status,stage,percent,error,out_dir,course_id,cancel_requested,created_at,updated_at) VALUES(?,?,?,?,'done','done',100,'',?,?,0,1,1)",(task_id,'节点截图','fixture','{}',str(out),course['id']))
    VisionModel.expected_b=(c.case/'data'/'video'/b/'notes'/'frames'/'b.jpg').read_bytes()
    c.model_config()
    cfg={'name':'节点视觉模型','provider':'custom','protocol':'chat_completions','base_url':f'http://127.0.0.1:{server.server_port}/v1','model':'vision-fixture','api_key':'','options':{'supports_images':True}}
    vision=c.api('/connections','POST',cfg)['id'];routes=c.api('/model-routes')
    c.api('/model-routes','PUT',{'revision':routes['revision'],'assignments':{'vision':vision}})
    job=c.api(f"/lessons/{lessons[0]['id']}/chat",'POST',{'question':'请查看第二个节点的截图，并和当前节点对比。'})['id']
    result=c.wait(job);assert result['status']=='done',result['error'];assert len(VisionModel.calls)==2,VisionModel.errors
    first=VisionModel.calls[0];assert 'read_lesson_images' in json.dumps(first['tools'])
    second=VisionModel.calls[1];assert any(m['role']=='tool' and 'image_count' in m.get('content','') for m in second['messages'])
    report={'ok':True,'checks':['current node image is automatically attached','chat with a frame selects the assigned vision model','read_lesson_images can attach another chapter frame through tool flow','same-course completed-video asset validation succeeds'],'ai_calls':'local deterministic vision fixture only','errors':VisionModel.errors}
    print(json.dumps(report,ensure_ascii=False,indent=2))
finally:c.close();server.shutdown();server.server_close()
