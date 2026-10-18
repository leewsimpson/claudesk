- change the font for the project name. use the standard font, not a blocky font.
- have different colours for sonnet, opus etc. to make it easier to see
- find more events to 'stream' to the user, not just actions like Bash. this will make it more interesting and interactive.  perhaps (if we have space) this should show a few lines. and scroll them?
asking a question will always be a higher priority than 'your turn'. 
I think we can drop the 'recent' session mode now since we merged it into priority mode.
we should include on the display how many agents are busy. perhaps with an icon for each one? with a colour code? idle / busy / asking question etc.  I know we will only have space for n number of them, but just have a +3 say if there is an overrun of 3 more agents.  we would typically expect 1-4 agents usually.



if an agent 'finished' but subagents are running, then treat it as busy. 

re the agent icons.  say we have two agents running there should be two green icons. (not 1). when the ux flips between them it should 'light up' the current one.

im not thinking that 'your turn' should only be shown for say 10 seconds, before considering that chat idle, and not priority to track. 



implement these as sonnet subagents:

-make the expiry dates much larger when you touch it

-make a short beep if a session finishes, and a different short beep if a session has a question

-your turn seems to get stuck - and not move on, after I answer.

-please also document the full set of functional requirements in a cohesive way.  include all requirements, but keep it as short and readable as possible.