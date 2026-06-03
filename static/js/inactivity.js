// inactivity.js
(function() {
    let timeoutMinutes = 30;
    let lastActivityTime = Date.now();
    let isWarningShown = false;
    let intervalId = null;
    let isAuthenticated = false;

    // Check auth and get timeout
    fetch('/api/check_auth')
        .then(res => res.json())
        .then(data => {
            if (data.authenticated) {
                isAuthenticated = true;
                timeoutMinutes = data.inactivity_timeout_minutes || 30;
                initInactivityTracker();
            }
        })
        .catch(err => console.error("Error checking auth for inactivity tracker", err));

    function resetTimer() {
        lastActivityTime = Date.now();
        if (isWarningShown) {
            hideWarningModal();
            isWarningShown = false;
        }
    }

    function initInactivityTracker() {
        // Track user activity
        const events = ['mousemove', 'mousedown', 'keypress', 'DOMMouseScroll', 'mousewheel', 'touchmove', 'MSPointerMove', 'scroll'];
        events.forEach(eventName => {
            document.addEventListener(eventName, resetTimer, true);
        });

        // Check inactivity every second
        intervalId = setInterval(checkInactivity, 1000);
        
        // Inject Modal CSS and HTML
        injectModal();
    }

    function checkInactivity() {
        const timeIdleMs = Date.now() - lastActivityTime;
        const timeIdleMinutes = timeIdleMs / 60000;
        const timeLeftMinutes = timeoutMinutes - timeIdleMinutes;

        if (timeLeftMinutes <= 0) {
            logoutUser();
        } else if (timeLeftMinutes <= 5) {
            showWarningModal(5);
        } else if (timeLeftMinutes <= 10) {
            showWarningModal(10);
        }
    }

    function showWarningModal(minutesLeft) {
        if (!isWarningShown) {
            const modal = document.getElementById('inactivityWarningModal');
            const textSpan = document.getElementById('inactivityMinutesSpan');
            if (modal && textSpan) {
                textSpan.innerText = minutesLeft;
                modal.style.display = 'flex';
                isWarningShown = true;
                
                // When warning is showing, we stop listening to background events resetting the timer
                // User MUST click "Stay Logged In"
            }
        } else {
            // Update the text if it changes from 10 to 5 while modal is already open
            const textSpan = document.getElementById('inactivityMinutesSpan');
            if (textSpan && textSpan.innerText !== minutesLeft.toString()) {
                textSpan.innerText = minutesLeft;
            }
        }
    }

    function hideWarningModal() {
        const modal = document.getElementById('inactivityWarningModal');
        if (modal) {
            modal.style.display = 'none';
        }
    }

    function logoutUser() {
        clearInterval(intervalId);
        fetch('/api/logout', { method: 'POST' })
            .then(() => {
                window.location.href = '/login.html';
            })
            .catch(() => {
                window.location.href = '/login.html';
            });
    }

    function injectModal() {
        const modalHtml = `
            <div class="modal-overlay" id="inactivityWarningModal" style="display: none; z-index: 9999;">
                <div class="modal" style="width: 350px; text-align: center;">
                    <h3 style="margin: 0; color: var(--md-sys-color-error, red);">Inactivity Warning</h3>
                    <p style="font-size: 14px; color: #444; margin: 16px 0;">
                        You will be logged out in <span id="inactivityMinutesSpan" style="font-weight: bold;"></span> minutes due to inactivity. 
                        Any data that you are currently working on will be lost.
                    </p>
                    <button class="btn-primary" id="stayLoggedInBtn" style="width: 100%;">Stay Logged In</button>
                </div>
            </div>
        `;
        document.body.insertAdjacentHTML('beforeend', modalHtml);
        
        document.getElementById('stayLoggedInBtn').addEventListener('click', (e) => {
            e.stopPropagation(); // prevent triggering the document click listener immediately again if we are modifying its behavior
            resetTimer();
            // Need to manually reset `lastActivityTime` here because we might have clicked the button 
            // after the warning was shown.
        });
    }

})();
