from unittest.mock import patch
import io,json,unittest
import curation,learn,smart
class Curation(unittest.TestCase):
    def test_balanced_does_not_reward_only_motion(self):
        weights=curation.profile_weights(learn.DEFAULT)
        self.assertGreater(weights['llm'],weights['motion']*4)
        self.assertEqual(curation.profile_weights(learn.DEFAULT,'action'),learn.DEFAULT)
        self.assertTrue(curation.filler('Like and subscribe. Hit the bell. We will start soon.'))
        self.assertFalse(curation.filler('I hit the wall but the car was still moving.'))
        self.assertFalse(curation.hook_supported('Mistake in life advice','Please follow me and hit the bell icon.'))
        self.assertEqual(curation.extract_hook('The police are behind us. No, the car is stuck.'),'No, the car is stuck')
    def test_quiet_transcript_candidates_cover_later_video(self):
        words=[{'start':i,'end':i+.7,'text':('actually' if i%37==0 else 'story')} for i in range(300)]
        candidates=curation.transcript_candidates(words,300,30,5)
        self.assertEqual(len(candidates),5);self.assertGreater(candidates[-1]['start'],200)
    def test_repeat_story_and_time_overlap_do_not_dominate(self):
        candidates=[{'start':0,'end':30,'rank':.9,'kind':'action','transcript':'police chase car crash'}, {'start':5,'end':35,'rank':.89,'kind':'action','transcript':'police chase car crash'}, {'start':40,'end':70,'rank':.88,'kind':'action','transcript':'police chase car crash'}, {'start':80,'end':110,'rank':.85,'kind':'humour','transcript':'my friend forgot the keys'}]
        chosen=curation.select(candidates,2)
        self.assertEqual(chosen[1]['kind'],'humour')
        self.assertEqual(curation.select(candidates,2,'action')[1]['start'],40)
    def test_unfounded_hook_and_context_only_evidence_fall_back(self):
        def response(payload):return io.BytesIO(json.dumps({'response':json.dumps(payload)}).encode())
        with patch('smart.urllib.request.urlopen',return_value=response({'score':9,'hook':'I won 500000 dollars','evidence':'I found my keys','kind':'story'})):
            result=smart._judge('fake','I found my keys under the chair after searching.')
        self.assertNotIn('500000',result['hook'])
        with patch('smart.urllib.request.urlopen',return_value=response({'score':8,'hook':'Secret winner exposed','evidence':'He won the prize','kind':'story'})):
            result=smart._judge('fake','[before] He won the prize [CLIP] I found my keys [after] Goodbye')
        self.assertEqual(result['hook'],'I found my keys')

    def test_dialogue_turns_and_setup_to_punchline_candidates(self):
        words=[
            {'start':50.0,'end':50.5,'text':'Wait'},{'start':50.5,'end':51.0,'text':'bro'},
            {'start':51.0,'end':51.5,'text':'why'},{'start':51.5,'end':52.0,'text':'are'},
            {'start':52.0,'end':52.5,'text':'you'},{'start':52.5,'end':53.2,'text':'driving?'},
            # pause > 0.75s then savage reply
            {'start':54.5,'end':55.0,'text':'Because'},{'start':55.0,'end':55.5,'text':'you'},
            {'start':55.5,'end':56.0,'text':'cant'},{'start':56.0,'end':56.5,'text':'even'},
            {'start':56.5,'end':57.0,'text':'afford'},{'start':57.0,'end':57.8,'text':'bus'},
            {'start':57.8,'end':58.5,'text':'fare!'},
            # pause then filler after payoff
            {'start':62.0,'end':62.5,'text':'Okay'},{'start':62.5,'end':63.0,'text':'moving'},
            {'start':63.0,'end':63.5,'text':'on.'},
        ]
        turns=curation.dialogue_turns(words)
        self.assertEqual(len(turns),3)
        cands=curation.transcript_candidates(words,120,25,2,min_len=8)
        self.assertTrue(len(cands)>=1)
        # Should include setup turn around 50.0s, not jump in middle of reply at 54.5s
        hit=min(cands,key=lambda c:abs(c['start']-50.0))
        self.assertLessEqual(hit['start'],50.1)
        self.assertGreaterEqual(hit['end'],58.5)

    def test_snap_story_arc_aligns_quotes_within_budget(self):
        words=[]
        t=60.0
        for tok in 'Wait so you really thought that car could fly bro ? Actually yeah I paid extra for the wings man ! Anyway lets walk away now'.split():
            words.append({'start':t,'end':t+0.4,'text':tok})
            t+=0.45
        arc=smart.snap_story_arc(
            words,
            old_start=64.0,
            old_end=70.0,
            start_quote='Wait so you really thought',
            end_quote='for the wings man',
            min_len=8.0,
            max_len=25.0,
            source_dur=90.0,
        )
        self.assertIsNotNone(arc)
        ns,ne=arc
        self.assertLess(ns,60.1)
        self.assertGreater(ne,69.0)
        self.assertGreaterEqual(ne-ns,8.0)
        self.assertLessEqual(ne-ns,25.0)
        # Missing/unmatched quotes should safely return None
        self.assertIsNone(smart.snap_story_arc(words,64.0,70.0,'completely fake quote','another hallucination',8.0,25.0,90.0))

    def test_smart_find_prefers_aligned_savage_reply_over_noise(self):
        # Simulated 100s video: loud noise at 15s (non-dialogue), quiet savage roast setup at 60s -> payoff at 78s
        words=[]
        def add_line(start_t,line):
            cur=start_t
            for tok in line.split():
                words.append({'start':round(cur,2),'end':round(cur+0.4,2),'text':tok})
                cur+=0.45
        add_line(15.0,'just car noise here')
        add_line(60.0,'Wait why did you even buy that broken scooter bro?')
        add_line(66.0,'Because at least my scooter starts unlike your career!')
        add_line(72.0,'Bro actually violated him in front of everyone lmao!')

        noise_clip={'start':10.0,'end':35.0,'title':'Activity highlight 1','score':80,'reason':'Peak: audio jump + motion','features':{'loud':0.9,'motion':0.9,'shout':0.8,'cuts':0.4}}

        def fake_judge(model,ctx,brief=''):
            if 'scooter' in ctx:
                return {'score':9.5,'title':'He violated him with that comeback','hook':'Why did he roast him like that?','kind':'humour','evidence':'starts unlike your career','focus_match':None,'start_quote':'Wait why did you even','end_quote':'in front of everyone lmao'}
            return {'score':3.0,'title':'Just car noise','hook':'Just car noise','kind':'action','evidence':'just car noise','focus_match':None,'start_quote':'','end_quote':''}

        with patch('smart.rank',return_value=[noise_clip]), \
             patch('smart._model',return_value='fake-model'), \
             patch('smart._judge',side_effect=fake_judge):
            clips,engine=smart.find('fake.mp4',100.0,count=2,length=25.0,report=lambda f,m:None,words=words,min_len=10.0,profile='balanced')

        self.assertGreaterEqual(len(clips),1)
        top=clips[0]
        self.assertEqual(top['kind'],'humour')
        self.assertLessEqual(top['start'],60.1)
        self.assertGreaterEqual(top['end'],75.5)
        self.assertIn('scooter',top['transcript'])
        self.assertTrue(top.get('story_snapped') or top['start']<=60.1)

    def test_rejects_hallucinated_prompt_trope_titles(self):
        def response(payload):return io.BytesIO(json.dumps({'response':json.dumps(payload)}).encode())
        with patch('smart.urllib.request.urlopen',return_value=response({'score':8,'title':'Bro lost keys in his OWN pocket','hook':'The car is still here','evidence':'The car is still here','kind':'action'})):
            res=smart._judge('fake','Close my eyes. The car is still here in the garage.')
        self.assertEqual(res['title'],'')

if __name__=='__main__':unittest.main()
